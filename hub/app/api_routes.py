import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app import magic_filter, master_filter, portfolio_import, trade_registry
from app.adapters.base import AdapterError
from app.config import settings
from app.db import db_cursor, get_config_value, list_logs, set_config_value
from app.engine_manager import start_engine_for_slave, stop_engine
from app.contract_specs import get_contract_spec
from app.sizing import resolve_margin_cap
from app.slaves import (
    delete_slave,
    get_slave,
    insert_slave,
    list_all_slaves,
    set_enabled,
    set_paused,
    update_slave,
)

logger = logging.getLogger(__name__)

router = APIRouter()

KNOWN_BROKER_TYPES = {"mt4", "schwab", "ibkr"}


class SlaveCreate(BaseModel):
    id: str
    name: str
    broker_type: str
    config: Dict[str, Any] = {}
    enabled: bool = True


class SlaveUpdate(BaseModel):
    name: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    paused: Optional[bool] = None
    # Was missing, so PATCH {"enabled": false} was silently dropped by
    # pydantic and the route answered 200 with the slave still enabled --
    # a no-op that reported success.
    enabled: Optional[bool] = None


class RiskUpdate(BaseModel):
    kill_switch_enabled: Optional[bool] = None
    trading_hours_enabled: Optional[bool] = None
    trading_hours_start: Optional[str] = None  # "HH:MM", UTC
    trading_hours_end: Optional[str] = None


def _validated_magic_filter(config: Optional[Dict[str, Any]]):
    """Parse a config's magic selection, or answer 400 saying what is wrong.

    Called before anything is written. A selection that cannot be read must
    not reach the database: persisted, it would stop the slave from
    starting on the next restart rather than on the request that broke it,
    and the connection between the two would be a day old by then.
    """
    if config is None:
        return None
    try:
        return magic_filter.parse(config)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _validated_route_deadlines(config) -> None:
    """Refuse a route whose entry_timeout or good_till cannot be read.

    HERE is config-load time -- somebody is saving, and is there to read
    the message. Routing does not validate, on purpose: it runs per
    signal, so raising there would take a whole slave's routing down over
    one mistyped word in one route.

    The specs are strings like "rth_close" or "26h" (app/order_timing.py).
    A typo in one is invisible until the evening a signal actually needs
    it, which for an ETF leg means the one moment nobody is watching.
    """
    if not isinstance(config, dict):
        return
    routes = config.get("routes")
    if not isinstance(routes, list):
        return

    from app.order_timing import OrderTimingError, resolve

    for index, entry in enumerate(routes):
        if not isinstance(entry, dict):
            continue
        for field in ("entry_timeout", "good_till"):
            value = entry.get(field)
            if value is None or isinstance(value, (int, float)):
                continue
            text = str(value).strip()
            if not text:
                continue
            try:
                resolve(text)
            except OrderTimingError as exc:
                where = entry.get("target") or entry.get("symbol") or f"#{index}"
                raise HTTPException(
                    400, f"route {where}: {field} {text!r} is not a deadline "
                         f"this hub can resolve -- {exc}"
                ) from exc

        # GTD without a deadline is the specific misconfiguration that
        # used to go out as an order that never expires.
        tif = entry.get("tif")
        if (isinstance(tif, str) and tif.strip().upper() == "GTD"
                and entry.get("good_till") is None
                and config.get("good_till") is None):
            where = entry.get("target") or entry.get("symbol") or f"#{index}"
            raise HTTPException(
                400, f"route {where}: tif GTD needs good_till -- a session "
                     f"boundary such as 'rth_close', or a number of seconds. "
                     f"Without one the broker is sent an order with no expiry, "
                     f"which is GTC by another name"
            )


def _validated_master_filter(config: Optional[Dict[str, Any]]):
    """Parse a config's master selection, or answer 400 saying what is wrong.

    Same reasoning as the magic selection: a list that cannot be read must
    not reach the database, or the slave fails to start on some later
    restart rather than on the request that broke it.
    """
    if config is None:
        return None
    try:
        return master_filter.parse(config)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _find_engine(request: Request, slave_id: str):
    for engine in request.app.state.engines:
        if engine.slave_id == slave_id:
            return engine
    return None


# How long one slave's position fetch may hold up a page that lists all of
# them. The adapters have their own timeouts -- the MT4 one is 45 seconds --
# which are right for a copy that must not be abandoned halfway, and far too
# long for a dashboard poll. This is the dashboard's own patience, not the
# broker's.
POSITIONS_TIMEOUT_S = 5.0


def _describe_sizing(sizing: Optional[Dict[str, Any]]) -> str:
    """One readable phrase for one sizing block.

    An absent block is not "none": a mirror slave without one converts the
    master's lots by point value, which is a real sizing decision and the
    one a reader most needs told, because nothing on screen would
    otherwise distinguish it from a slave sizing itself.
    """
    sizing = sizing or {}
    mode = sizing.get("mode")
    if not mode:
        return "mirrors the master's lots"
    if mode == "pct_risk":
        pct = sizing.get("risk_pct")
        base = sizing.get("capital_base", "balance")
        ceiling = sizing.get("max_risk_pct")
        # LED WITH risk_pct UNTIL 2026-11-16, and that figure is not used.
        # apply_master_risk() replaces it with what the master's order
        # actually staked on every signal a modern bridge sends, so the
        # line read "1.00% of balance" while 2% arrived -- a number on
        # screen that nothing honours. Chris: "the sizing display is
        # stale".
        #
        # What actually decides the size is said instead, with risk_pct
        # named as the fallback it has become: a master too old to
        # publish its own risk still sizes from it, so it is not dead,
        # just no longer the headline.
        text = f"the master's staked risk, against {base}"
        if isinstance(ceiling, (int, float)):
            text += f", capped {ceiling:.2%}"
        if isinstance(pct, (int, float)):
            text += f" ({pct:.2%} if the master cannot say)"
        return text
    if mode == "dollar_notional":
        return f"${sizing.get('notional')} notional"
    if mode == "fixed_contracts":
        return f"{sizing.get('contracts')} contract(s) fixed"
    if mode == "lot_multiplier":
        return f"master lots x{sizing.get('multiplier')}"
    return str(mode)


def _tally(blocks, label: str) -> str:
    """Several sizing blocks described as one line."""
    blocks = list(blocks)
    counts: Dict[str, int] = {}
    for block in blocks:
        described = _describe_sizing(block)
        counts[described] = counts.get(described, 0) + 1
    if len(counts) == 1:
        return f"{len(blocks)} {label}, all {next(iter(counts))}"
    parts = ", ".join(f"{n}x {d}" for d, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    return f"{len(blocks)} {label}: {parts}"


def _per_target_sizing(config: Dict[str, Any]) -> Dict[str, Any]:
    """The {"MGC": {...}, "GLD": {...}} form, if that is what this is.

    resolve_sizing_config accepts sizing either as one shared block or as
    a block per target symbol, told apart by whether the values are
    dicts. Read as a single block, the per-target form has no `mode` at
    all -- so it described itself as "mirrors the master's lots", which on
    an autonomous slave is both wrong and reassuring, the worst pair.
    """
    sizing = config.get("sizing") or {}
    return {k: v for k, v in sizing.items() if isinstance(v, dict)}


def _split_summary(config: Dict[str, Any]) -> Optional[str]:
    """How this slave's entries reach the market, if not in one print.

    None when nothing is configured, which is every slave until one is.
    Reported because the splitter changes WHAT ARRIVES AT THE BROKER for a
    signal -- four orders over two minutes instead of one -- and a setting
    that does that while appearing on no screen is how a surprise gets
    built into a money-moving system.
    """
    from app.order_split import resolve_split

    slave_slices = config.get("entry_split_slices")
    slave_interval = config.get("entry_split_interval")
    lines = []
    slices, interval = resolve_split(None, None, slave_slices, slave_interval)
    if slices:
        lines.append(f"entries split into {slices} over {interval:g}s")

    # Per route, because a route's own setting wins and a slave-level line
    # alone would describe something that is not happening.
    for entry in config.get("routes") or []:
        r_slices, r_interval = resolve_split(
            entry.get("split_slices"), entry.get("split_interval"),
            slave_slices, slave_interval,
        )
        if not r_slices or (r_slices, r_interval) == (slices, interval):
            continue
        # `target` may be a PREFERENCE LIST -- ["GC", "MGC"] is one
        # position, first tradeable wins -- so the first candidate is the
        # name for it. Printing the list itself reads like two routes.
        target = entry.get("target") or entry.get("targets") or "?"
        if isinstance(target, list):
            target = target[0] if target else "?"
        lines.append(f"{target}: {r_slices} over {r_interval:g}s")
    return "; ".join(lines) or None


def _sizing_summary(config: Dict[str, Any]) -> str:
    """How this slave sizes, in one line, in all three shapes it takes.

    `ibkr-etf-1` carries sizing on each of its twenty routes and none at
    the slave level, so reporting the slave-level block alone showed
    `null` -- which reads as unconfigured when it is configured twenty
    times over. That is worse than saying nothing.
    """
    per_target = _per_target_sizing(config)
    if per_target:
        return _tally(per_target.values(), "targets")

    if config.get("sizing"):
        return _describe_sizing(config["sizing"])

    routes = config.get("routes") or []
    if not routes:
        return _describe_sizing(None)
    return _tally((r.get("sizing") for r in routes), "routes")


def _cap(blocks: List[Optional[Dict[str, Any]]]) -> Any:
    """The refusal ceiling in force, which on a routed slave is a RANGE.

    "mixed" was accurate and useless. ibkr-paper-1 carries 20% at the
    slave level, nine routes inherit it, and the ETHUSDRR/MET route
    overrides it to 3.5% -- so the card asserted 20% of a slave where one
    route is nearly six times tighter, and then asserted nothing at all.
    The two numbers that bound it are what a reader wants, and they fit
    in the same space. Chris, 2026-11-18: "show the cap as a range".

    `unbounded` is the case worth keeping separate: a block with no
    max_risk_pct refuses nothing, and folding that into a maximum would
    report a ceiling where there is none.
    """
    values = [(b or {}).get("max_risk_pct") for b in blocks]
    numbers = sorted(
        v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)
    )
    if not numbers:
        return None

    unbounded = len(numbers) != len(values)
    if not unbounded and numbers[0] == numbers[-1]:
        return numbers[0]
    return {"min": numbers[0], "max": numbers[-1], "unbounded": unbounded}


def _sizing_blocks(config: Dict[str, Any]) -> List[Optional[Dict[str, Any]]]:
    """Every sizing block actually in force on this slave.

    One block for a slave that carries one, a block per target for the
    {"MGC": {...}} form, and a block per route where routes carry their
    own -- merged over the slave block, because merge_sizing lets a route
    name only the keys it changes and reading such a route alone reports
    the slave's own ceiling as absent.
    """
    per_target = _per_target_sizing(config)
    if per_target:
        return list(per_target.values())

    slave_block = config.get("sizing") or None
    routes = config.get("routes") or []
    if routes and any(r.get("sizing") for r in routes):
        return [{**(slave_block or {}), **(r.get("sizing") or {})} for r in routes]
    return [slave_block]


def _sizing_facts(config: Dict[str, Any]) -> Dict[str, Any]:
    r"""The same facts as `sizing_summary`, as values rather than a sentence.

    Every screen that shows a slave was folding its own line out of that
    sentence, and a sentence drifts. When the pct_risk wording changed on
    2026-11-16 the Risk tab's own test for it (/\d+\.\d+% of/) stopped
    matching, so the card printed the raw summary where a calibration line
    belonged -- and the dashboard went on reading a ceiling back out with
    a regex over "capped 2.50%". Chris, looking at the slave column:
    "stale info".

    Four values, decided here once, so the tiles, the list, the Risk tab
    and the ops hub cannot answer differently:

      mode    where the SIZE comes from -- the master's staked risk, or
              the master's lot count carried across unchanged
      basis   what a percentage is a percentage OF
      cap     the ceiling past which a signal is refused
      scale   this slave's calibration against what the EA signalled

    "mixed" rather than one of the values means the blocks in force do
    not agree, which on a twenty-route slave is a real state and reading
    it as any single answer would be a lie about nineteen of them.
    """
    blocks = _sizing_blocks(config)

    def agreed(read):
        seen = []
        for block in blocks:
            value = read(block or {})
            if value not in seen:
                seen.append(value)
        return seen[0] if len(seen) == 1 else "mixed"

    def mode_of(block: Dict[str, Any]) -> str:
        mode = block.get("mode")
        # The two live shapes, named for what they DO. pct_risk stakes
        # what the master staked -- apply_master_risk replaces risk_pct on
        # every signal a modern bridge sends -- and no block at all sends
        # the master's lot count across unchanged. The other three modes
        # are their own answer and are returned as they are.
        if not mode:
            return "mirror"
        return "master" if mode == "pct_risk" else mode

    def basis_of(block: Dict[str, Any]) -> Optional[str]:
        if not block.get("mode"):
            return None
        # compute_size reads balance when nothing says otherwise, so a
        # pct_risk block without the key is sized against balance and the
        # screen should say balance rather than nothing.
        return block.get("capital_base", "balance") if block["mode"] == "pct_risk" else None

    return {
        "mode": agreed(mode_of),
        "basis": agreed(basis_of),
        "cap_pct": _cap(blocks),
        # 1.0 is a SETTING, not an absence: it means this slave takes the
        # EA's signalled risk unscaled. Reported as a number so no screen
        # has to decide what a null means.
        "risk_scale": float(config.get("risk_scale") or 1.0),
        # How many strategies are off that headline figure. The figures
        # themselves are on the Risk calibration row; this is the count
        # that says to go and look.
        "scale_overrides": len(config.get("risk_scale_by_magic") or {}),
    }


def _describe_route_sizing(block: Optional[Dict[str, Any]]) -> str:
    """A route's sizing, which may be whole, absent, or a partial override.

    merge_sizing lets a route carry only the keys it changes, so
    `{"max_risk_pct": 0.035}` means "the slave's sizing, with a higher
    ceiling". Read as a block in its own right it has no `mode` and so
    described itself as the no-sizing case -- the master's lots -- on a
    slave that risks a percentage of its own balance. One such route
    exists today, on ETHUSD, and nothing on screen would have shown that
    its ceiling is more than double the others'.
    """
    if not block:
        return "slave default"
    if block.get("mode"):
        return _describe_sizing(block)

    bits = []
    if isinstance(block.get("risk_pct"), (int, float)):
        bits.append(f"{block['risk_pct']:.2%}")
    if block.get("capital_base"):
        bits.append(f"of {block['capital_base']}")
    if isinstance(block.get("max_risk_pct"), (int, float)):
        bits.append(f"capped {block['max_risk_pct']:.2%}")
    for key in ("contracts", "notional", "multiplier", "rounding"):
        if block.get(key) is not None:
            bits.append(f"{key} {block[key]}")
    return "slave default, " + ", ".join(bits) if bits else "slave default"


def _route_rows(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each route, flattened to what a reader needs to judge it.

    The slave-level summary says "20 routes, all 1.00% of balance", which
    answers how much and not what. On futures that is the half that
    matters: which contract month, whether the broker holds the stop, and
    whether the order may work outside regular hours are all per route,
    and all of them decide what a copy actually becomes.
    """
    rows: List[Dict[str, Any]] = []
    for route in config.get("routes") or []:
        target = route.get("target")
        rows.append({
            "symbol": route.get("symbol"),
            "magic": route.get("magic"),
            # A route may name several targets. The first that resolves is
            # taken -- and, since 2026-11-15, the next one is tried when a
            # book is at its leg or aggregate-risk capacity, which is what
            # the extra names are for.
            "target": target if isinstance(target, list) else [target],
            "direction": route.get("direction"),
            "target_direction": route.get("target_direction"),
            "order_type": route.get("order_type") or "market",
            "outside_rth": bool(route.get("outside_rth")),
            # How long the entry lives at the broker, and how long this
            # engine waits for it. Shown because the pair is what decides
            # whether a leg opened in the evening can still be open at the
            # next session -- and because setting one without the other is
            # the configuration that looks right and does nothing.
            "tif": route.get("tif"),
            "entry_timeout": route.get("entry_timeout"),
            # Only meaningful with GTD, and the one thing that makes GTD
            # different from GTC. Shown beside them so "GTD" with nothing
            # here is visible as the misconfiguration it is.
            "good_till": route.get("good_till"),
            # False means the copier holds the stop itself and the broker
            # has no resting order -- worth seeing, because it decides
            # whether the position is protected while the hub is down.
            "broker_brackets": route.get("broker_brackets"),
            "month_slot": route.get("month_slot"),
            "sizing": _describe_route_sizing(route.get("sizing")),
            # This route's OWN order splitter, which WINS over the
            # slave-level one. Shown because it was not: the gold route
            # carried "3 over 5s" while the slave card said nothing, so
            # clearing the slave-level setting left a split running that
            # no screen would own up to.
            #
            # 0 is not absent. It is a route opting OUT of a slave-wide
            # split, which is a decision and reads as one.
            "split_slices": route.get("split_slices"),
            "split_interval": route.get("split_interval"),
            "atr_period": route.get("atr_period"),
            "risk_management": route.get("risk_management") or None,
        })
    return rows


def _slave_summary_extras(slave) -> Dict[str, Any]:
    """Settings that decide whether, and into what, a signal is copied."""
    try:
        selection = magic_filter.parse(slave.config)
        magic_summary = selection.describe()
        magic_dict = selection.as_dict()
    except ValueError as exc:
        # A filter that will not parse is refused at PATCH time, so this is
        # a config written before that check or edited by hand. Saying so
        # beats showing "every magic" over a selection that is not running.
        magic_summary = f"unreadable: {exc}"
        magic_dict = None

    try:
        masters = master_filter.parse(slave.config)
        master_summary = masters.describe()
        master_dict = masters.as_dict()
    except ValueError as exc:
        master_summary = f"unreadable: {exc}"
        master_dict = None

    roll = slave.config.get("contract_roll") or None
    return {
        "master_filter": master_dict,
        "master_filter_summary": master_summary,
        "magic_filter": magic_dict,
        "magic_filter_summary": magic_summary,
        "contract_roll": roll,
        "routes": _route_rows(slave.config),
        # How much of the configured risk a leg carries. 1.0 everywhere by
        # default, which means "the EA's own target risk, unchanged".
        "risk_scale": slave.config.get("risk_scale"),
        # Per EA. The futures and ETF legs have far less leverage than the
        # CFD account the strategies were sized on, so this is set per
        # magic rather than per slave.
        "risk_scale_by_magic": slave.config.get("risk_scale_by_magic") or None,
        # What risk is measured against when it is not the broker's own
        # figure. Two settings, separate on purpose: the adjustment
        # corrects a figure that is wrong, the floor overrides one that is
        # right. Both are in account currency.
        "balance_adjustment": slave.config.get("balance_adjustment") or None,
        "min_risk_capital": slave.config.get("min_risk_capital") or None,
    }


async def _fetch_positions(engine, account_types) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for account_type in account_types:
        for pos in await engine.adapter.get_open_positions(account_type):
            out.append({
                "symbol": pos.symbol,
                "quantity": pos.quantity,
                "average_price": pos.average_price,
                "market_value": pos.market_value,
                "unrealized_pnl": pos.unrealized_pnl,
            })
    return out


async def _positions_within(engine, account_types):
    """This slave's positions, or None if it did not answer in time.

    NEVER CANCELS THE FETCH. A ZMQ REQ socket is strictly lock-step --
    send, receive, send, receive -- and cancelling between the two leaves
    it expecting a reply that nobody will read. Every later call on that
    socket then dies with "Operation cannot be accomplished in current
    state", so a page timeout would take the slave down rather than just
    skip it. That was observed: wrapping the fetch in wait_for turned a
    slow slave into a permanently broken one.

    So the request runs to the adapter's own timeout, which is sized for a
    copy that must not be abandoned halfway. This only bounds how long the
    PAGE waits for it.

    One fetch in flight per slave, shared by every caller. Without that, a
    dashboard polling every few seconds queues request after request behind
    the adapter's lock, and they arrive long after anyone wanted them.
    """
    task = getattr(engine, "_positions_task", None)
    if task is None or task.done():
        task = asyncio.ensure_future(_fetch_positions(engine, account_types))
        # Someone must retrieve the exception even when no page is waiting
        # by the time it fails, or asyncio logs it as never retrieved.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        engine._positions_task = task

    done, _ = await asyncio.wait({task}, timeout=POSITIONS_TIMEOUT_S)
    if not done:
        return None
    return task.result()


def describe_mode(config: Dict[str, Any]) -> str:
    """What this slave actually does with a signal, in words.

    The raw value is "mirror" or "autonomous" and both have stopped being
    true descriptions of anything. "mirror" is read as "copies the master's
    lots", and that is what it meant when a mirror slave had no sizing of
    its own. Two of the four live slaves are mode=mirror with a pct_risk
    block: they size from their own capital through the same compute_size
    the autonomous engines use, and mirror nothing but the stop LEVEL. A
    word on screen that means the opposite of what it says is worse than no
    word, because somebody sizes a position against it.

    What the mode genuinely decides is two things, so say those:

      where the stop comes from   the master's level, or this slave's ATR
      what gets traded            the same symbol, or a routed instrument

    Returned from here rather than built in the UI so the dashboard, the
    slave cards and the ops hub cannot drift into three different answers.
    """
    mode = (config or {}).get("mode", "mirror")
    routes = (config or {}).get("routes") or []

    if mode == "autonomous":
        stop = "own stops from ATR"
        # "routed" WAS SAID EVEN WITH NO ROUTES, which is the opposite of
        # true: routing_is_strict() is false without a `routes` key, so
        # such a slave takes every signal on its own symbol through
        # symbol_map. mt5-dwx-futures-1 read "own stops from ATR, routed"
        # while routing nothing at all.
        if routes:
            where = (f"{len(routes)} routed instrument"
                     f"{'' if len(routes) == 1 else 's'}")
        elif (config or {}).get("symbol_map"):
            where = "the master's symbols, mapped"
        else:
            where = "the master's own symbols"
        return f"{stop}, {where}"

    # Mirror. The stop is the master's either way; the size is the question.
    if (config or {}).get("sizing"):
        return "master's stops, own size"
    return "master's stops and lots"


def _trades_dated_contracts(config: Dict[str, Any]) -> bool:
    """Does any target on this slave have an expiry to roll out of?

    get_contract_spec() carries listed futures only, so a stock or ETF
    answers None -- which is exactly the question being asked. A slave
    with no routes at all trades the master's own symbols, and those are
    CFDs, which do not roll either.
    """
    for route in (config or {}).get("routes") or []:
        target = route.get("target")
        for name in (target if isinstance(target, list) else [target]):
            if name and get_contract_spec(name) is not None:
                return True
    return False


# A loop that has stopped consuming looks, from every other field on
# this page, exactly like a loop with nothing to do. These three numbers
# are what tell them apart. STALL_WARN_S is only how long a queue may sit
# untouched before the summary says so out loud -- the engine is not
# restarted on the strength of it.
STALL_WARN_S = 60.0


def _consume_health(engine) -> Optional[Dict[str, Any]]:
    """Whether this slave's consume loop is still draining its queue.

    Four engines stopped consuming on 2026-11-16 and the only symptom was
    an absence: signals that reached one slave and never reached another.
    Every field the dashboard had -- connected, running, paused -- was
    still true, because they describe the adapter and the object, not the
    loop. `alive` is the task itself; `queue_depth` with an old
    `last_consumed_at` is a stall in progress whatever the task says.
    """
    if engine is None:
        return None
    queue = getattr(engine, "queue", None)
    task = getattr(engine, "_consume_task", None) or getattr(engine, "_task", None)
    last = float(getattr(engine, "last_consumed_at", 0.0) or 0.0)
    depth = queue.qsize() if queue is not None else None
    idle = round(time.time() - last, 1) if last else None
    # Backed up AND untouched. A depth on its own is normal -- signals
    # arrive in bursts and are drained in milliseconds.
    stalled = bool(
        (task is not None and task.done())
        or (depth and (idle is None or idle > STALL_WARN_S))
    )
    return {
        "queue_depth": depth,
        "last_consumed_at": round(last, 1) if last else None,
        "seconds_since_consumed": idle,
        # False here means the loop has ENDED: every signal from now on
        # is dropped, and nothing else on this page would say so.
        "alive": None if task is None else not task.done(),
        "stalled": stalled,
    }


async def _slave_summary(request: Request, slave) -> Dict[str, Any]:
    engine = _find_engine(request, slave.id)
    mode = slave.config.get("mode", "mirror")
    watchdog = getattr(engine, "watchdog", None) if engine is not None else None
    summary: Dict[str, Any] = {
        "id": slave.id,
        "name": slave.name,
        "broker_type": slave.broker_type,
        "mode": mode,
        # The raw value stays -- the hub reporter sends it, and the ATR and
        # contract-roll sections key off it. This is the line for a reader.
        "mode_label": describe_mode(slave.config),
        # Switchable, but only while the slave is flat. Changing it swaps
        # CopyEngine for AutonomousCopyEngine, and position_store is keyed
        # by slave, so the incoming engine would adopt open positions and
        # protect them under rules they were never opened under -- one aims
        # at the master's stop level, the other trails its own from ATR.
        # Reported rather than left for the UI to guess, so the control is
        # disabled for the same reason the API refuses.
        "mode_editable": not held_position_count(slave.id),
        "mode_locked_reason": (
            f"holding {held_position_count(slave.id)} position(s)"
            if held_position_count(slave.id) else None
        ),
        "enabled": slave.enabled,
        "paused": engine.paused if engine is not None else slave.paused,
        "running": engine is not None,
        "connected": watchdog.connected if watchdog is not None else None,
        # The account this slave actually trades, as the broker reports it.
        # None until the terminal has said; the UI and the hub both read
        # that as "not known yet" rather than as an answer.
        "account": getattr(getattr(engine, "adapter", None), "account", None) or None,
        "positions": None,
        "positions_error": None,
        "atr_period": slave.config.get("atr_period") if mode == "autonomous" else None,
        # Reported for BOTH modes. It used to be autonomous-only, from when a
        # mirror slave had no sizing of its own and simply carried the
        # master's lots across. A mirror slave with a `sizing` block now
        # sizes from its own capital through the same compute_size the
        # autonomous engines use -- so hiding it here meant a setting that
        # decides what gets traded was live in the engine and absent from
        # every screen that shows the slave.
        "sizing": slave.config.get("sizing"),
        # Which bars each strategy's ATR is measured on. Surfaced because
        # a stop translated against the wrong timeframe is wrong by a
        # multiple and nothing else on screen would show it -- and because
        # a mirror slave has no routes, so this table is the only place it
        # can be said at all.
        "bar_size_by_magic": slave.config.get("bar_size_by_magic") or None,
        "bar_size": slave.config.get("bar_size") or None,
        "risk_management": slave.config.get("risk_management") if mode == "autonomous" else None,
        # Both decide whether a signal becomes a trade at all, and both were
        # invisible: netting.allow_opposing is why a hedged leg copies or is
        # refused, and margin.max_pct_of_free is why a size gets reduced.
        "netting": slave.config.get("netting") or None,
        "margin": slave.config.get("margin") or None,
        # The ceiling ACTUALLY IN FORCE, from whichever key carries it.
        # The card used to read margin.max_pct_of_free directly and so
        # showed no ceiling on the two slaves that had one, while showing
        # one on the slave whose engine never read it.
        "margin_cap_pct": resolve_margin_cap(slave.config),
        # Whether anything this slave trades EXPIRES. Rolling is a futures
        # idea: a share of UGL has no front month and no next one, so the
        # contract-roll row on an ETF slave was offering to schedule two
        # market orders for something that cannot happen. Chris: "ETFs do
        # not need a contract roll either".
        "rolls_contracts": _trades_dated_contracts(slave.config),
        # A line a reader can act on without opening the JSON, and the only
        # place the per-route case is represented at all.
        "sizing_summary": _sizing_summary(slave.config),
        # The same facts as numbers. See _sizing_facts: the screens read
        # these, so a change of wording above cannot quietly change what
        # the slave column says it stakes.
        "sizing_facts": _sizing_facts(slave.config),
        # Whether editing slave-level sizing would do anything. Routes carry
        # their own and win over the shared block, so offering a slave-level
        # control on a route-based slave is a setting that saves cleanly and
        # changes nothing -- the worst kind.
        "sizing_per_route": bool(
            _per_target_sizing(slave.config)
            or (not slave.config.get("sizing") and slave.config.get("routes"))),
        # Is this slave's loop still taking signals off its queue? See
        # _consume_health: nothing else on this page can answer that.
        "consume": _consume_health(engine),
        # Whether entries go out in one print or in slices over a window.
        # None on every slave that has not configured it.
        "split_summary": _split_summary(slave.config),
        # How a RESTING entry follows the market: steps, how far apart,
        # and how far it may drift from where it started. Reported as the
        # three together, because any one of them alone decides nothing
        # -- an interval longer than the trade means it never fires at
        # all, which is what ibkr-etf-1 was doing with 60s against 30s
        # trades.
        "entry_chase": (
            {"steps": int(slave.config.get("entry_chase_steps") or 0),
             "interval_s": float(slave.config.get("entry_chase_interval") or 300.0),
             "max_pct": float(slave.config.get("entry_chase_max_pct") or 0.01)}
            if slave.config.get("entry_chase_steps") else None),
        # Whether this slave's adapter can split an entry AT ALL. The
        # fields travel on every OrderRequest and only IBKR acts on them,
        # so offering the control on an MT slave would be a setting that
        # saves cleanly and changes nothing -- the kind this file has had
        # to go back and gate twice already.
        #
        # None when no engine is running, which is "not known yet" rather
        # than "no".
        "supports_order_split": (
            bool(getattr(getattr(engine, "adapter", None),
                         "supports_order_split", False))
            if engine is not None else None),
        **_slave_summary_extras(slave),
    }

    if engine is not None:
        account_types = ["futures", "brokerage"] if slave.broker_type == "schwab" else [None]
        try:
            fetched = await _positions_within(engine, account_types)
            if fetched is None:
                # A terminal that is shut, or a bridge that stopped
                # answering. Reported as this slave's problem rather than
                # allowed to become the whole page's: a closed Darwinex
                # terminal took /status past two minutes and the dashboard
                # never rendered at all.
                summary["positions_error"] = (
                    f"no answer within {POSITIONS_TIMEOUT_S:g}s -- is the terminal open?")
            else:
                summary["positions"] = fetched
        except NotImplementedError:
            summary["positions_error"] = "not supported for this broker"
        except AdapterError as exc:
            summary["positions_error"] = str(exc)

    return summary


async def _all_slave_summaries(request: Request) -> List[Dict[str, Any]]:
    """Every slave's summary, gathered at once rather than one after another.

    Sequentially, a page listing six slaves waited for six broker round
    trips end to end, so the slowest one set the page's speed and several
    slow ones added up. They have nothing to do with each other.
    """
    slaves = list_all_slaves()
    return list(await asyncio.gather(
        *(_slave_summary(request, slave) for slave in slaves)))


@router.get("/slaves")
async def get_slaves(request: Request):
    return {"slaves": await _all_slave_summaries(request)}


@router.post("/slaves")
async def create_slave(payload: SlaveCreate, request: Request):
    if payload.broker_type not in KNOWN_BROKER_TYPES:
        raise HTTPException(400, f"unknown broker_type {payload.broker_type!r}")
    if get_slave(payload.id) is not None:
        raise HTTPException(409, f"slave id {payload.id!r} already exists")
    _validated_magic_filter(payload.config)
    _validated_master_filter(payload.config)
    _validated_route_deadlines(payload.config)

    slave = insert_slave(payload.id, payload.name, payload.broker_type, payload.config, payload.enabled)

    if slave.enabled:
        try:
            engine = await start_engine_for_slave(
                slave, request.app.state.bus, request.app.state.events, request.app.state.notifier
            )
        except Exception as exc:
            delete_slave(slave.id)
            raise HTTPException(400, f"could not start slave: {exc}") from exc
        request.app.state.engines.append(engine)

    return await _slave_summary(request, slave)


@router.get("/slaves/{slave_id}")
async def get_one_slave(slave_id: str):
    """One slave's STORED CONFIG, whole.

    PATCH replaces config_json rather than merging into it, so anything
    editing a slave has to send the entire object back. Without a way to
    read it first, an editor would have to reconstruct it from the
    summary -- which omits routes, mirror_map, host and ports -- and
    saving would quietly delete every one of them.
    """
    slave = get_slave(slave_id)
    if slave is None:
        raise HTTPException(404, f"no slave with id={slave_id!r}")
    return {
        "id": slave.id,
        "name": slave.name,
        "broker_type": slave.broker_type,
        "enabled": slave.enabled,
        "paused": slave.paused,
        "config": slave.config,
    }


def held_position_count(slave_id: str) -> int:
    """Open rows the HUB holds for this slave. 0 when it holds none.

    The registry, not an engine's in-memory dict. The first version of
    this read `engine._positions` and was wrong in a way the UI displayed
    as a green light: CopyEngine has no `_positions` at all and never
    writes position_store, so every MIRROR slave counted 0 however much it
    held. mt5-dwx-futures-1 reported "switchable" while holding eight
    positions.

    trade_registry is written by BOTH engines (copy_engine.py:452,
    autonomous_copy_engine.py), so it is the one source that answers for
    either -- and it is what the hub believes it holds, which is the thing
    a switch puts at risk.
    """
    return len(trade_registry.get_all_open_for_slave(slave_id))


def _refuse_switch_while_holding(slave_id: str, switching: tuple) -> None:
    """A mode switch is only safe on a flat slave.

    THE REASON WAS WRONG when this was written, and the correction makes
    it worse rather than milder. It said the incoming engine would ADOPT
    these positions and manage them under rules they were never opened
    under. It does not adopt them: position_store is written only by the
    autonomous engine, and CopyEngine ignores it entirely. So a switch
    ABANDONS them.

    Abandoned means the broker still holds the position and nothing in the
    hub is tracking it. The master's CLOSE arrives, the new engine looks
    for a position it has no record of, and the leg stays open -- the
    shape of the untracked strays that already took hours to chase.

    Refusing is the only answer. Not a warning: there is nothing the
    operator could do about it afterwards except notice.
    """
    held = held_position_count(slave_id)
    if not held:
        return
    raise HTTPException(409, (
        f"{slave_id} is holding {held} position(s). Switching from "
        f"{switching[0]} to {switching[1]} starts a different engine, and the new "
        f"one would have no record of them -- the master's CLOSE would not reach "
        f"them and they would sit open at the broker untracked. Close them, or "
        f"wait for them to close, then switch."
    ))


def _mode_switch(slave, config) -> Optional[tuple]:
    """(from, to) when this edit changes which engine runs, else None.

    Pulled out because a mode change has to be decided before anything is
    written: it is refused whole when the slave holds positions, and a
    half-applied switch would leave the stored config describing an engine
    that is not the one running.
    """
    if not config or "mode" not in config:
        return None
    before = (slave.config or {}).get("mode", "mirror")
    after = config.get("mode") or "mirror"
    if after not in ("mirror", "autonomous"):
        raise HTTPException(400, (
            f"{after!r} is not a mode -- it chooses the engine, and there are "
            f"two: 'mirror' or 'autonomous'"
        ))
    return None if after == before else (before, after)


# What the adapter reads from its OWN attributes every time it is used,
# rather than from the config. Each is safe to change between orders --
# none of them describes the connection, and none is remembered inside an
# order already placed.
#
# THE CONNECTION DETAILS ARE DELIBERATELY NOT HERE. host, port, client_id
# and account are read once, to open a session; rewriting them on a live
# adapter would leave it connected to one place and labelled another.
# Those still need a restart, and the UI says so.
_LIVE_ADAPTER_TUNABLES = {
    "entry_chase_steps": ("entry_chase_steps", int, 0),
    "entry_chase_interval": ("entry_chase_interval", float, 300.0),
    "entry_chase_max_pct": ("entry_chase_max_pct", float, 0.01),
    "entry_split_slices": ("entry_split_slices", int, 0),
    "entry_split_interval": ("entry_split_interval", float, 0.0),
    "quote_fallback": ("quote_fallback", str, "strict"),
}


def _refresh_adapter_tunables(adapter, config: Dict[str, Any]) -> None:
    """Push the per-use settings onto a running adapter.

    The adapter reads these in its constructor, which runs once at
    startup. PATCH live-updates the engine, so a route's setting took
    effect immediately while a slave-level one sat in the config doing
    nothing until the next restart -- the card reading "entries split
    into 3 over 5s" while 831 MET went out in a single order.

    That is a setting which saves cleanly and does nothing, and this file
    has had to go back and gate three of them. Refreshing the adapter is
    cheaper than adding a fourth.
    """
    if adapter is None:
        return
    for key, (attr, cast, default) in _LIVE_ADAPTER_TUNABLES.items():
        if not hasattr(adapter, attr):
            continue
        try:
            setattr(adapter, attr, cast(config.get(key, default)))
        except (TypeError, ValueError):
            # A value that will not cast is a config error, not a reason
            # to abandon the rest of the refresh or fail the save.
            logger.warning(
                "slave config %s=%r cannot be applied to the adapter",
                key, config.get(key),
            )


@router.patch("/slaves/{slave_id}")
async def patch_slave(slave_id: str, payload: SlaveUpdate, request: Request):
    slave = get_slave(slave_id)
    if slave is None:
        raise HTTPException(404, f"no slave with id={slave_id!r}")

    takes = _validated_magic_filter(payload.config)
    from_masters = _validated_master_filter(payload.config)
    _validated_route_deadlines(payload.config)

    # A mode change is not a config edit; it is a different engine. Worked
    # out before anything is written, because the switch has to be refused
    # whole rather than half-applied.
    switching = _mode_switch(slave, payload.config)
    if switching is not None:
        _refuse_switch_while_holding(slave_id, switching)

    if payload.name is not None or payload.config is not None:
        slave = update_slave(slave_id, name=payload.name, config=payload.config)
        engine = _find_engine(request, slave_id)
        if engine is not None and payload.config is not None and hasattr(engine, "slave_config"):
            # live-updates symbol_map/sizing/risk_management for autonomous
            # engines; broker connection details (host/account IDs) still
            # need a hub restart to take effect
            engine.slave_config = slave.config
            engine.atr_period = slave.config.get("atr_period", 14)
            engine.risk_config = slave.config.get("risk_management", {})
            if hasattr(engine, "roll_config"):
                engine.roll_config = slave.config.get("contract_roll", {})
            _refresh_adapter_tunables(getattr(engine, "adapter", None),
                                      slave.config)
        if payload.config is not None:
            # Held by the bus, not the engine: the selection decides what
            # reaches this slave's queue in the first place. Updated even
            # when no engine is running, which is a no-op the bus ignores.
            request.app.state.bus.set_magic_filter(slave_id, takes)
            request.app.state.bus.set_master_filter(slave_id, from_masters)

        if switching is not None:
            # Same stop/start the enabled toggle does, in the same order and
            # for the same reason: start_engine_for_slave reads the mode
            # from the stored config, so the write above has to land first.
            engine = _find_engine(request, slave_id)
            if engine is not None:
                await stop_engine(engine, request.app.state.bus)
                request.app.state.engines.remove(engine)
            slave = get_slave(slave_id)
            if slave.enabled:
                engine = await start_engine_for_slave(
                    slave, request.app.state.bus, request.app.state.events,
                    request.app.state.notifier,
                )
                request.app.state.engines.append(engine)
            logger.warning(
                "slave=%s switched from %s to %s -- %s engine now running",
                slave_id, switching[0], switching[1],
                switching[1] if slave.enabled else "no",
            )

    if payload.paused is not None:
        set_paused(slave_id, payload.paused)
        engine = _find_engine(request, slave_id)
        if engine is not None:
            engine.paused = payload.paused
        slave = get_slave(slave_id)

    if payload.enabled is not None and payload.enabled != slave.enabled:
        set_enabled(slave_id, payload.enabled)
        engine = _find_engine(request, slave_id)
        if payload.enabled and engine is None:
            slave = get_slave(slave_id)
            engine = await start_engine_for_slave(
                slave, request.app.state.bus, request.app.state.events, request.app.state.notifier
            )
            request.app.state.engines.append(engine)
        elif not payload.enabled and engine is not None:
            await stop_engine(engine, request.app.state.bus)
            request.app.state.engines.remove(engine)
        slave = get_slave(slave_id)

    return await _slave_summary(request, slave)


@router.post("/slaves/{slave_id}/import/portfolio")
async def import_portfolio(
    slave_id: str, document: Dict[str, Any], request: Request, dry_run: bool = True,
    mode: str = portfolio_import.MODE_REPLACE,
):
    """Apply a Portfolio Manager export to this slave.

    The file says which strategies a portfolio holds and what share of each
    EA's signal to take; this writes those as the two keys the engine
    already reads. The contract is docs/portfolio-import.md.

    DRY RUN BY DEFAULT. An import replaces a slave's whole strategy
    selection -- a magic the file does not mention is one the slave stops
    taking -- so the question "what would this change" has to be
    answerable without answering it by doing it. The same plan comes back
    either way, so what was approved and what happened are the same words.

    `mode=add` merges instead, for assigning one newly approved strategy
    to a slave that is already running a book without re-exporting that
    book and risking a stale copy of it. It stays opt-in, and replace
    stays the default, because after an additive import no single document
    describes what the slave takes -- the plan's `selection_after` and the
    source block's `contributors` are what keep that answerable.

    The write goes through patch_slave rather than around it. That route
    validates the selection before anything is stored, updates the bus so
    the change takes effect without a restart, and leaves the engine's
    live tunables consistent -- reimplementing two of those three here is
    how an import comes to be a slightly different kind of save.
    """
    slave = get_slave(slave_id)
    if slave is None:
        raise HTTPException(404, f"no slave with id={slave_id!r}")

    try:
        portfolio = portfolio_import.parse(document)
    except portfolio_import.PortfolioImportError as exc:
        # 400 with the reason in words: whoever is holding the file is the
        # one who can fix it, and "invalid" would send them to the logs.
        raise HTTPException(400, str(exc)) from exc

    if mode not in portfolio_import.MODES:
        raise HTTPException(
            400, f"mode must be one of {', '.join(portfolio_import.MODES)}")

    plan = portfolio_import.plan(slave.config, portfolio, mode)
    if dry_run:
        return {"applied": False, "plan": plan}

    # Read-modify-write: PATCH replaces config_json wholesale, so the new
    # config is this slave's own config with two keys changed.
    try:
        config = portfolio_import.apply(slave.config, portfolio, mode=mode)
    except ValueError as exc:
        # The add-onto-everything refusal, in the words the plan already
        # showed: 400 because the file is fine and the request is not.
        raise HTTPException(400, str(exc)) from exc
    await patch_slave(slave_id, SlaveUpdate(config=config), request)
    logger.info(
        "slave=%s imported portfolio %s (%s) rev=%s %s: %d strategies, "
        "selection now %s",
        slave_id, portfolio.id, portfolio.name, portfolio.revision, mode,
        len(portfolio.strategies), plan["selection_after"],
    )
    return {"applied": True, "plan": plan}


@router.delete("/slaves/{slave_id}/import/portfolio")
async def remove_portfolio(slave_id: str, request: Request, dry_run: bool = True):
    """Take the portfolio back off this slave.

    APPLYING ONE IS NOT ITS OWN INVERSE, which is why this exists. An
    import writes the selection AND the per-strategy scales, and removing
    only the selection -- the half that is visible on screen -- leaves the
    scales in force over a slave that now takes every strategy again. On
    mt5-icm-1 that happened minutes after the first live import: three
    scales left behind, two of them halving a strategy, and the only sign
    of it a "+3 EA" badge that read like a stale display.

    Clears whatever is there rather than what an import would have left,
    because the two drift: a selection can be edited or deleted by hand,
    and the scales outlive it.

    Dry run by default, like the import, and for the same reason: removing
    a selection means the slave takes EVERY strategy again, which is the
    largest change this can make and the one least visible afterwards.
    """
    slave = get_slave(slave_id)
    if slave is None:
        raise HTTPException(404, f"no slave with id={slave_id!r}")

    plan = portfolio_import.removal_plan(slave.config)
    if dry_run or plan["nothing_to_remove"]:
        return {"removed": False, "plan": plan}

    config = portfolio_import.remove(slave.config)
    await patch_slave(slave_id, SlaveUpdate(config=config), request)
    logger.info(
        "slave=%s portfolio removed: %d magic(s) deselected, %d scale(s) cleared%s",
        slave_id, len(plan["magics_dropped"]), len(plan["scales_dropped"]),
        " -- it now takes EVERY strategy" if plan["widens_to_every_magic"] else "",
    )
    return {"removed": True, "plan": plan}


@router.delete("/slaves/{slave_id}")
async def remove_slave(slave_id: str, request: Request):
    slave = get_slave(slave_id)
    if slave is None:
        raise HTTPException(404, f"no slave with id={slave_id!r}")

    engine = _find_engine(request, slave_id)
    if engine is not None:
        await stop_engine(engine, request.app.state.bus)
        request.app.state.engines.remove(engine)

    delete_slave(slave_id)
    return {"status": "ok"}


@router.get("/trades")
async def get_trades(limit: int = 200, since: float | None = None):
    return {"trades": trade_registry.list_trades_with_copies(limit, since)}


@router.get("/config")
async def get_config():
    with db_cursor() as cur:
        rows = cur.execute("SELECT key, value FROM config").fetchall()
    return {"config": {row["key"]: row["value"] for row in rows}}


@router.patch("/config")
async def patch_config(payload: Dict[str, str]):
    for key, value in payload.items():
        set_config_value(key, value)
    return {"status": "ok"}


@router.get("/risk")
async def get_risk():
    return {
        "kill_switch_enabled": get_config_value("kill_switch_enabled") == "true",
        "trading_hours_enabled": get_config_value("trading_hours_enabled") == "true",
        "trading_hours_start": get_config_value("trading_hours_start") or "00:00",
        "trading_hours_end": get_config_value("trading_hours_end") or "23:59",
    }


@router.patch("/risk")
async def patch_risk(payload: RiskUpdate):
    if payload.kill_switch_enabled is not None:
        set_config_value("kill_switch_enabled", "true" if payload.kill_switch_enabled else "false")
        logger.warning("kill switch %s via API", "ENABLED" if payload.kill_switch_enabled else "disabled")
    if payload.trading_hours_enabled is not None:
        set_config_value("trading_hours_enabled", "true" if payload.trading_hours_enabled else "false")
    if payload.trading_hours_start is not None:
        set_config_value("trading_hours_start", payload.trading_hours_start)
    if payload.trading_hours_end is not None:
        set_config_value("trading_hours_end", payload.trading_hours_end)
    return await get_risk()


@router.get("/status")
async def get_status(request: Request):
    receiver = request.app.state.receiver
    slaves = await _all_slave_summaries(request)
    return {
        "uptime_seconds": round(time.time() - request.app.state.start_time, 1),
        "master": {
            "sub_port": settings.zmq_sub_port,
            "pull_port": settings.zmq_pull_port,
            "last_heartbeat_by_account": receiver.last_heartbeat,
            # Which build each master is running, so nobody has to hash
            # .ex4 files to find out. Absent for a master on a bridge
            # older than 1.04.
            "bridge_version_by_account": getattr(receiver, "bridge_version", {}),
        },
        "slaves": slaves,
    }


@router.get("/logs")
async def get_logs(lines: int = 200, level: Optional[str] = None):
    rows = list_logs(limit=lines, level=level.upper() if level else None)
    formatted = [
        f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['ts']))} {r['level']:<8} {r['logger']}: {r['message']}"
        for r in reversed(rows)  # list_logs returns newest-first; display wants oldest-first like a tailed file
    ]
    return {"lines": formatted}
