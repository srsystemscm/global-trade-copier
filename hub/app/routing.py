"""Routing a master signal to slave targets.

Several strategies routinely run on one master account and trade the same
symbol. On MT4 they're separate tickets; on a netting broker like IBKR they
are not -- two strategies long GC become one 2-lot position, and long plus
short cancel outright. The autonomous engine also manages a stop per tracked
position, so two stops against one netted position can fire and flip the
account.

So each strategy gets its own contract month: same root, same contract size
(strategies stay risk-equivalent), different conId, cannot net. `magic` is the
link -- it's what identifies the strategy on the master side.

Two modes, chosen by whether the slave config has a `routes` key:

- `routes` present: strict. A signal whose (symbol, magic) matches no route is
  refused. That's deliberate -- on a live account, an unrecognised strategy
  silently landing on slot 0 and netting against a known one is the worst
  available outcome.
- `routes` absent: the legacy `symbol_map` behaviour, every signal routed to
  slot 0. Keeps existing slaves (and all mirror-mode slaves) working.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app.models import Signal
from app.symbol_mapper import map_symbol


@dataclass
class Route:
    """One resolved destination for a signal on one slave."""

    target: str
    month_slot: int = 0
    magic: Optional[int] = None
    # Which master this route accepts signals from. None matches any, which
    # is the right default for a single-master hub; with several masters,
    # magic alone cannot tell two of them apart when they run the same EA.
    account: Optional[str] = None
    sizing: Optional[Dict[str, Any]] = None
    risk_management: Optional[Dict[str, Any]] = None
    # ATR is a property of the strategy that set the stop, not of the
    # account the copy lands in. Two strategies on one slave can use
    # different periods, and a slave-wide setting would silently apply one
    # of them to both -- translating the other's stop against an ATR it
    # never meant. None falls back to the slave's own default.
    atr_period: Optional[int] = None
    # The bars that period counts. Same reasoning: a strategy measuring its
    # ATR on H4 and a slave measuring the same multiple on daily bars are
    # comparing two different volatilities, and nothing in the numbers would
    # say so. None means the adapter's own default (daily).
    bar_size: Optional[str] = None
    # ETF legs fill in the evening session, where IBKR refuses market
    # orders outright. Both of these are needed: a limit order without
    # outside_rth waits for the open, and outside_rth on a market order is
    # rejected.
    order_type: str = "market"
    outside_rth: bool = False
    # How far through the quote to place the limit, as a fraction. Crossing
    # the spread is the point -- a limit sitting at the bid in a thin
    # evening book is a signal that quietly never becomes a position.
    limit_offset_pct: float = 0.0
    # How long the entry stays alive at the broker, and how long this engine
    # waits for it. Both were adapter-wide, which is what stopped a Sunday
    # evening ETF entry from ever working: DAY expires at that session's
    # close, so an order placed at 18:00 ET cannot survive to Monday's
    # pre-market, and the 900s abandon timer cancelled it long before the
    # TIF mattered anyway.
    #
    # They are a pair. GTC without a longer wait is still cancelled by this
    # engine; a longer wait without GTC leaves the engine watching an order
    # the broker already expired. Setting one and not the other is the
    # configuration that looks right and does nothing.
    tif: Optional[str] = None
    # Seconds, or a session boundary like "rth_open" -- see
    # app/order_timing.py. A boundary is resolved when the order is placed,
    # which is the only time "the next open" has an answer.
    entry_timeout: Optional[Any] = None
    # The BROKER's deadline, used when `tif` is GTD: the same grammar as
    # entry_timeout, resolved to IBKR's goodTillDate.
    #
    # GTD was accepted by the adapter's TIF list and then sent with no date
    # at all, which IBKR either rejects or treats as GTC. So a route could
    # ask for "expire at the open" and get "never expires" -- the failure
    # mode being an entry that rests indefinitely, long after the signal
    # that justified it has gone.
    good_till: Optional[Any] = None
    # Which way this route trades. None takes both, which is right for a
    # futures leg that can be short as easily as long. An ETF leg usually
    # cannot: the long-side proxies here have no inverse twin, so without
    # this a SELL on the master would SHORT a leveraged ETF -- overnight,
    # where borrow is scarce and the position is the opposite of the one
    # intended.
    direction: Optional[str] = None
    # Which way to trade the TARGET, when that differs from the signal.
    # Inverse ETFs are long-only instruments: you express a short view by
    # BUYING one. So a route matching direction "SELL" trades
    # target_direction "BUY" on a different symbol. None follows the signal,
    # which is right for a futures leg that simply shorts the same contract.
    target_direction: Optional[str] = None
    # How much of the configured risk this strategy carries on this slave.
    # None falls back to the slave's own risk_scale, then to 1.0.
    risk_scale: Optional[float] = None
    # Whether to rest broker-side stop/target orders for this route. ETF
    # legs set this false: those orders do not execute in extended hours, so
    # resting them achieves nothing while leaving GTC orders to strand when
    # the entry is cancelled. Such a leg is closed by the master's CLOSE.
    broker_brackets: bool = True
    # Candidate contracts for THIS one position, in order of preference.
    # Not to be confused with the config's plural `targets`, which fans one
    # signal out into several positions. `target` remains the first
    # candidate, so anything keyed on "the route's instrument" -- the
    # deferral and its log lines -- is unchanged.
    candidates: List[str] = field(default_factory=list)
    # One contract month per candidate, parallel to `candidates`.
    #
    # `month_slot` above is the ENTRY's, and for a long time it was the
    # only one -- so a preference list could walk across instruments and
    # never across months. That is the wrong way round for futures: the
    # account's own answer to two strategies wanting the same contract is
    # the NEXT MONTH, a separate position with its own stop, and a
    # levered ETF is the thing you fall back to when the months run out
    # rather than the first alternative reached.
    #
    # Empty means "the entry's slot for every candidate", which is what
    # every route written before this parsed to.
    month_slots: List[int] = field(default_factory=list)

    def candidate_slots(self) -> List[Tuple[str, int]]:
        """(target, month_slot) in the order they should be tried."""
        names = self.candidates or [self.target]
        slots = self.month_slots or []
        return [(name, int(slots[i]) if i < len(slots) else self.month_slot)
                for i, name in enumerate(names)]

    def for_candidate(self, index: int) -> "Route":
        """This route as it applies to one candidate.

        Everything downstream reads `route.target` and `route.month_slot`
        -- the contract resolve, the netting scope, the position key, the
        deferral key. Replacing both here is what lets a chain walk months
        without threading a slot through every one of those call sites.
        """
        from dataclasses import replace

        name, slot = self.candidate_slots()[index]
        return replace(self, target=name, month_slot=slot)
    # Per-strategy netting policy, overriding the slave's. A pyramiding
    # strategy may stack three legs where everything else on the slave
    # stacks none.
    netting: Optional[Dict[str, Any]] = None
    # Place this route's entry as N orders over a window instead of one,
    # collapsing into ONE tracked position -- one instrument, one row, one
    # pair of protective legs, one thing to roll. For a size the book
    # cannot absorb in a single print.
    #
    # None on either falls back to the slave's own entry_split_slices /
    # entry_split_interval, then to off. Only the IBKR adapter acts on
    # them; a route that asks for a split on an adapter that cannot do one
    # is logged rather than quietly ignored.
    split_slices: Optional[int] = None
    split_interval: Optional[float] = None


def _deadline(value: Any) -> Optional[Any]:
    """A deadline as written: seconds, or a session-boundary spec.

    DELIBERATELY DOES NOT VALIDATE. The first version of this resolved the
    spec here to reject a typo early, which was wrong twice over: this
    function runs on the SIGNAL path -- resolve_routes() is called per
    signal, not at startup -- so a bad spec in one route would have raised
    out of routing and stopped every signal to that slave from routing at
    all. One mistyped word in one route, and the whole slave goes quiet.

    A bad spec now costs exactly one order: the adapter refuses it with an
    AdapterError naming the route's symbol, and the other routes are
    unaffected. The typo is caught earlier anyway, at the API, where the
    config is saved and someone is there to read the message -- see
    _validated_route_deadlines in api_routes.py.

    A number still becomes a float, as it always did.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)

    text = str(value).strip()
    return text or None


def routing_is_strict(slave_config: Dict[str, Any]) -> bool:
    return slave_config.get("routes") is not None


def _magic_match(declared: Any, actual: Optional[int]) -> Tuple[Optional[int], bool]:
    """Does this route's magic accept the signal's, and which one matched?

    `magic` may be one number or a list of them. The list form is what a
    master running thirty or forty origin EAs needs: several strategies
    routinely want the same instrument on the same slave, and writing a
    near-identical route for each is how one of them comes to differ by a
    typo nobody notices.

    The matched magic is returned rather than the declaration, so a Route
    built from a list still says which strategy it was built for.
    """
    if declared is None:
        return None, True       # an explicit catch-all for that symbol
    if isinstance(declared, (list, tuple, set, frozenset)):
        wanted = {int(m) for m in declared}
        return actual, actual is not None and actual in wanted
    declared_int = int(declared)
    return declared_int, actual == declared_int


def resolve_routes(slave_config: Dict[str, Any], signal: Signal) -> List[Route]:
    """Destinations for this signal on this slave, or [] if it isn't routed.

    An entry with no `magic` matches any strategy for that symbol -- an
    explicit catch-all, opted into rather than implied. One with a list of
    magics matches any of them.

    This decides which INSTRUMENT a signal becomes. Whether the slave hears
    the signal at all is `magic_filter`, applied once in the Signal Bus;
    the two are deliberately separate, because a mirror slave has no routes
    and still needs to take a selection of strategies.
    """
    routes_cfg = slave_config.get("routes")
    if routes_cfg is None:
        return [Route(target=t) for t in map_symbol(slave_config, signal.symbol)]

    matched: List[Route] = []
    for entry in routes_cfg:
        if entry.get("symbol") != signal.symbol:
            continue
        magic, magic_ok = _magic_match(entry.get("magic"), signal.magic)
        if not magic_ok:
            continue
        account = entry.get("account")
        if account is not None and signal.account != str(account):
            continue
        direction = entry.get("direction")
        if direction is not None and signal.direction != str(direction).upper():
            continue

        # Two different ideas, deliberately separate keys:
        #   "target":  ["NG", "MNG"]   one position, preferred contract first
        #   "targets": ["MGC", "GLD"]  one position on each
        # Allowing both at once would make "three names" ambiguous between
        # three positions and three fallbacks, so it is refused outright.
        fan_out = entry.get("targets")
        target_entry = entry.get("target")
        if fan_out is not None and isinstance(target_entry, (list, tuple)):
            raise ValueError(
                f"route for {entry.get('symbol')!r} gives both a `targets` "
                f"fan-out and a `target` preference list; use one or the other"
            )

        if fan_out is not None:
            groups = [[t] for t in ([fan_out] if isinstance(fan_out, str) else fan_out)]
        elif target_entry is None:
            groups = []
        elif isinstance(target_entry, str):
            groups = [[target_entry]]
        else:
            groups = [[str(t) for t in target_entry]]

        # One slot per candidate, in the same order. A bare `month_slot`
        # still applies to the whole group, so every route written before
        # this parses to exactly what it did.
        slots_entry = entry.get("month_slots")
        if slots_entry is None:
            group_slots: List[int] = []
        else:
            group_slots = [int(x) for x in slots_entry]
            # Said out loud rather than padded. A list one short is a
            # typo, and silently giving the last candidate the entry's
            # slot would put a leg on a contract nobody chose.
            if fan_out is None and groups and len(group_slots) != len(groups[0]):
                raise ValueError(
                    f"route for {entry.get('symbol')!r} gives {len(group_slots)} "
                    f"month_slots for {len(groups[0])} target(s); they are "
                    f"positional, so there must be one each"
                )

        for group in groups:
            target = group[0]
            matched.append(
                Route(
                    target=target,
                    # The head candidate's slot, so a route that is never
                    # expanded still describes its own first destination.
                    month_slot=(int(group_slots[0]) if group_slots and fan_out is None
                                else int(entry.get("month_slot", 0))),
                    magic=magic,
                    account=None if account is None else str(account),
                    sizing=entry.get("sizing"),
                    risk_management=entry.get("risk_management"),
                    atr_period=(None if entry.get("atr_period") is None
                                else int(entry["atr_period"])),
                    bar_size=entry.get("bar_size"),
                    order_type=entry.get("order_type", "market"),
                    outside_rth=bool(entry.get("outside_rth", False)),
                    limit_offset_pct=float(entry.get("limit_offset_pct", 0.0)),
                    tif=(None if entry.get("tif") is None
                         else str(entry["tif"]).upper()),
                    # NOT float() any more. A timeout may be written as the
                    # session boundary it means -- "rth_open" -- and
                    # float("rth_open") is a ValueError that takes the whole
                    # routing table down on load. A number still becomes a
                    # float, so every existing `entry_timeout: 93600` parses
                    # to exactly what it did before.
                    entry_timeout=_deadline(entry.get("entry_timeout")),
                    good_till=_deadline(entry.get("good_till")),
                    direction=(None if entry.get("direction") is None
                               else str(entry["direction"]).upper()),
                    target_direction=(None if entry.get("target_direction") is None
                                      else str(entry["target_direction"]).upper()),
                    risk_scale=(None if entry.get("risk_scale") is None
                                else float(entry["risk_scale"])),
                    broker_brackets=bool(entry.get("broker_brackets", True)),
                    candidates=list(group),
                    month_slots=list(group_slots) if fan_out is None else [],
                    netting=entry.get("netting"),
                    split_slices=(None if entry.get("split_slices") is None
                                  else int(entry["split_slices"])),
                    split_interval=(None if entry.get("split_interval") is None
                                    else float(entry["split_interval"])),
                )
            )
    return matched


def configured_targets(slave_config: Dict[str, Any]) -> List[Tuple[str, int]]:
    """Every (target, month_slot) this config can route a signal to.

    Independent of any signal, because startup has none: a target reachable
    only by a SELL on one magic still has to resolve before that signal
    arrives. Covers the singular `target` as a string and as a preference
    list, and the plural `targets` fan-out, since any of them can name an
    instrument that does not exist at the broker.
    """
    out: List[Tuple[str, int]] = []
    seen = set()
    for entry in slave_config.get("routes", []) or []:
        slot = int(entry.get("month_slot", 0))
        names = []
        fan_out = entry.get("targets")
        target_entry = entry.get("target")
        if fan_out is not None:
            names += [fan_out] if isinstance(fan_out, str) else list(fan_out)
        if isinstance(target_entry, str):
            names.append(target_entry)
        elif isinstance(target_entry, (list, tuple)):
            names += [str(t) for t in target_entry]
        for name in names:
            key = (str(name), slot)
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def describe_refusal(slave_config: Dict[str, Any], signal: Signal) -> str:
    """Why a signal wasn't routed, phrased so the fix is obvious."""
    if routing_is_strict(slave_config):
        # Rendered as text before being sorted and de-duplicated. A `magic`
        # may now be a list, which is unhashable -- and even as tuples,
        # sorting raised the moment one entry on a symbol had a magic and
        # another had the catch-all, because None and an int do not compare.
        # Either way the message that explains a refusal would itself raise.
        known = sorted({
            "symbol=%s magic=%s account=%s direction=%s" % (
                e.get("symbol"), e.get("magic"),
                e.get("account"), e.get("direction"),
            )
            for e in slave_config.get("routes", [])
        })
        return (
            f"no route for symbol={signal.symbol} magic={signal.magic} "
            f"account={signal.account!r} -- unrouted signals are "
            f"refused so an unknown strategy can't land on another strategy's contract. "
            f"Configured routes: {'; '.join(known)}"
        )
    return f"no symbol_map entry for master symbol={signal.symbol}"
