import asyncio
import contextlib
import datetime as dt
import logging
from dataclasses import dataclass
import time
from typing import Any, Dict, Optional, Tuple

from app import trade_registry
from app.trade_registry import order_ref
from app.adapters.base import (
    AccountSummary,
    AdapterError, BrokerAdapter, EntryNeverFilled, OrderRequest,
)
from app.atr import compute_atr
from app.contract_specs import ContractSpec, get_contract_spec
from app.events import EventBus
from app.models import Signal
from app.notifier import Notifier
from app.risk_controls import is_within_trading_hours
from app.session_gate import SessionGateMixin
from app.sizing import (
    resolve_balance_adjustment,
    apply_master_risk, capital_base_amount, compute_size, merge_sizing,
    resolve_margin_cap,
    resolve_risk_scale,
    risk_figures,
    resolve_sizing_config,
    resolve_bar_size,
)
from app.contract_roll import expiry_backstop, roll_sequence, volume_crossover
from app import deferred_store, position_store
from app.routing import (
    Route, configured_targets, describe_refusal, resolve_routes,
)

logger = logging.getLogger(__name__)

# How long stop() waits for its tasks before abandoning them. Generous
# enough that a task mid-await finishes unwinding, short enough that a
# shutdown with several engines behind it still completes promptly.
STOP_GRACE_SECONDS = 5.0

# How long one cancellation gets before it is asked again.
#
# A cancellation can be LOST, and the measured race is specific: when
# cancel() arrives in the window between a put() resolving the queue's
# getter future and the consume task waking to take it, `_fut_waiter` is
# already done. Future.cancel() therefore returns False, Task.cancel()
# falls back to setting `_must_cancel = True` -- a deferred cancellation --
# and that one goes missing. The task finishes what it was doing, loops
# round, and parks on a FRESH future that nothing has cancelled.
#
# Asking again fixes it, because by then the task is parked on that new
# future and Future.cancel() succeeds. Short, because the window closes
# as soon as the task next parks.
CANCEL_RETRY_SECONDS = 0.25


@dataclass
class Refusal:
    """Why a candidate was turned away, and whether the next one may be tried.

    `overflowable` separates a capacity limit from a rule. Running out of
    netting legs or of margin on one instrument is exactly what the next
    candidate in the list is for; an opposing-direction rule or a
    correlated-risk budget is not something a sibling product escapes, and
    treating it as such would subvert the limit while appearing to honour it.
    """

    reason: str
    overflowable: bool = False
    # Overflowable only onto ANOTHER CONTRACT OF THE SAME SYMBOL.
    #
    # The opposing rule needs both answers at once. Another month of the
    # same future is a position the account can genuinely hold beside the
    # first, so the chain should walk to it. A different INSTRUMENT is the
    # case the rule exists for: the long-side proxies here are long-only
    # levered ETFs, and "overflowing" a short onto one would open the very
    # position being refused, on a ticker where it cannot even be held.
    same_symbol_only: bool = False


class Unavailable(str):
    """A rejection reason meaning "could not", not "declined".

    The difference decides whether a signal is retried or dropped, and
    getting it the wrong way round is bad in both directions: dropping a
    "could not" throws away a trade the master is still in, while
    retrying a "declined" argues with a policy every thirty seconds until
    the ceiling.

    A str subclass ON PURPOSE. These reasons are joined into log lines
    and events all over this module; subclassing means none of that has
    to know this type exists, and a reason that loses its marker degrades
    to today's behaviour rather than crashing.

    Marked where the reason is PRODUCED rather than matched by text
    later. The text here is ours, but it embeds the broker's wording, and
    pinning behaviour to IBKR's phrasing for a closed market is exactly
    the sort of thing that works until the day it does not.
    """

    __slots__ = ()


class AutonomousCopyEngine(SessionGateMixin):
    """Autonomous-mode copy engine: one instance per slave.

    Unlike mirror mode, this does not copy the master's absolute SL/TP.
    Instead, for each OPEN it:

    1. Back-calculates the ATR multiple the master's own SL/TP represent,
       using `signal.atr` (the master's own iATR() value, since fxDreema
       can't yet publish its internal ATR multiple directly -- see
       bridge_ea/TradeCopierBridge.mq4).
    2. Fans out across this slave's symbol_map (one master symbol can open
       several slave instruments, e.g. XAUUSD -> MGC and GLD).
    3. For each target, pulls that instrument's own ATR + current quote
       from the adapter and reapplies the same ATR multiple to compute a
       slave-native SL/TP.
    4. Sizes the order via the sizing engine (fixed/lot-multiplier/%risk/
       $notional) using the adapter's own account balance/equity.

    It follows MODIFY the only way it can: by re-deriving the ATR multiple
    the master's new levels represent and reapplying it to this instrument,
    the same translation OPEN uses. Copying the master's absolute price
    would put a gold CFD level on a GC futures contract.

    A background monitor loop also manages breakeven + trailing per
    position, so the two can disagree: a master that widens its stop while
    this leg has already moved to breakeven will see the monitor pull the
    stop back in on its next pass, because the monitor only ever moves a
    stop favourably. Last writer wins, as in mirror mode.

    It still follows CLOSE: when the master closes, all slave legs close.
    """

    def __init__(
        self,
        slave_id: str,
        adapter: BrokerAdapter,
        queue: "asyncio.Queue[Signal]",
        slave_config: Dict[str, Any],
        paused: bool = False,
        events: Optional[EventBus] = None,
        notifier: Optional[Notifier] = None,
    ) -> None:
        self.slave_id = slave_id
        self.adapter = adapter
        self.queue = queue
        self.paused = paused
        self.events = events
        self.notifier = notifier
        self.slave_config = slave_config
        self.atr_period = slave_config.get("atr_period", 14)
        self.risk_config = slave_config.get("risk_management", {})
        self.roll_config = slave_config.get("contract_roll", {})
        # Warn-once, so a missing expiry backstop is said plainly and not
        # repeated every check interval for the life of the process.
        self._warned_no_backstop = False
        # Follow the master's MODIFY by re-deriving this leg's stops from the
        # ATR multiple the master's new levels represent. Off means the leg
        # is managed solely by the trailing monitor below, which is how this
        # engine behaved before.
        self.follow_master_modify = slave_config.get("follow_master_modify", True)
        # An open the broker cannot accept yet is held and retried rather
        # than dropped. CME halts its whole complex 17:00-18:00 ET, and an
        # MT4 server on GMT+2/+3 opens its daily bar right on that boundary
        # -- so a D1 strategy's entry lands inside the halt roughly once a
        # day. Dropped, it fills on the CFD legs and silently does not exist
        # on the futures one, with no registry row for reconciliation to
        # catch.
        defer = slave_config.get("defer_unavailable", {})
        self.defer_enabled = defer.get("enabled", True)
        self.defer_retry_seconds = defer.get("retry_seconds", 30)
        # 90 minutes covers the 60-minute halt with room for a late reopen.
        self.defer_max_seconds = defer.get("max_seconds", 5400)
        self.defer_poll_seconds = defer.get("poll_seconds", 5)
        # keyed (master_account, master_ticket, target, month_slot)
        self._deferred: Dict[tuple, dict] = {}
        # symbol -> ContractSpec, or False for "asked, cannot answer".
        # An instrument's contract size does not change under a running
        # hub, and the SYMBOLS round trip is on the signal path.
        self._broker_specs: Dict[str, Any] = {}
        # background fill collectors; held so they aren't garbage collected
        # mid-flight and so stop() can cancel them
        self._fill_tasks: set = set()
        # An exit the broker cannot take yet is held and retried, not
        # dropped. The equity session is shut for most of the day, so a CFD
        # stop hit in the evening has to be executed when the market next
        # opens -- which is what a person would do by hand.
        #
        # Separate knobs from the OPEN deferral on purpose: an exit has to
        # happen eventually, so it waits far longer. The default covers a
        # weekend, because a Friday evening close legitimately waits for
        # Monday.
        dc = slave_config.get("defer_close", {})
        self.defer_close_enabled = dc.get("enabled", True)
        self.defer_close_retry_seconds = dc.get("retry_seconds", 60)
        self.defer_close_max_seconds = dc.get("max_seconds", 259200)   # 72h
        self.defer_close_poll_seconds = dc.get("poll_seconds", 10)
        # keyed (master_account, master_ticket, slave_symbol)
        self._deferred_closes: Dict[tuple, dict] = {}
        # How much deliberate netting to permit. The broker nets, so several
        # same-direction legs become one position -- which is wanted here
        # (weekly trend, then pullback, then breakout) but has to be bounded.
        # allow_opposing defaults to false because the opposite side does not
        # open a position on a netting account, it reduces the one held.
        self.netting_policy = slave_config.get("netting", {}) or {}
        # Targets preflight found to resolve to the wrong contract size, as
        # {symbol: reason}. Treated as a per-candidate refusal, so a tier
        # steps past a blocked one and a single-target route says why.
        self.blocked_targets: Dict[str, str] = {}
        # What preflight found, once it has run: {targets, resolved, at}.
        # None means it has not finished (or this adapter cannot resolve
        # contracts at all), which is not the same as "nothing resolved".
        self.preflight: Optional[Dict[str, Any]] = None
        self._preflight_done = asyncio.Event()
        self._preflight_task: Optional[asyncio.Task] = None
        self.preflight_wait_seconds = float(
            slave_config.get("preflight_wait_seconds", 30.0))
        self._last_roll_check = 0.0

        # Keyed (master_account, master_ticket, slave_symbol): ticket
        # numbers are per master account, so the account has to be in the key
        # or two masters' positions collide in here as well as in the tables.
        self._positions: Dict[Tuple[str, int, str], dict] = {}
        self._consume_task: Optional[asyncio.Task] = None
        # When this engine last took a signal off its queue. A stalled
        # loop is otherwise invisible from outside -- the only symptom
        # is an absence, and an absence looks exactly like a quiet
        # master. Surfaced on /status.
        self.last_consumed_at: float = 0.0
        self._monitor_task: Optional[asyncio.Task] = None
        self._deferred_task: Optional[asyncio.Task] = None
        # Declared here and not only in start(), because stop() reads it.
        # An engine built but never started -- one whose restore() raised,
        # or any caller that changes its mind -- made stop() die with
        # AttributeError instead of shutting down.
        self._deferred_close_task: Optional[asyncio.Task] = None

    async def restore(self) -> None:
        """Reload what was in flight when the hub last stopped.

        Called before the engine starts consuming signals, so a restart is
        invisible to a position's lifecycle: the trailing monitor picks it
        back up and a later CLOSE still finds it.
        """
        restored = 0
        for key, pos in position_store.load_all(self.slave_id):
            _master_account, master_ticket, slave_symbol = key
            try:
                await self.adapter.restore_position(
                    pos["slave_ticket"], {**pos, "slave_symbol": slave_symbol}
                )
            except Exception as exc:
                # Keep the engine's own record either way -- losing it would
                # strand the position entirely. A failed adapter restore just
                # means the broker-side handle has to be rebuilt later.
                logger.error(
                    "slave=%s could not restore adapter state for %s slave_ticket=%s: %s",
                    self.slave_id, slave_symbol, pos["slave_ticket"], exc,
                )
            self._positions[key] = pos
            restored += 1

        # Which of those have an entry still resting at the broker. Kept in
        # memory only: it describes this run, not the position, and
        # persisting it would outlive the fact.
        #
        # Asked once, here, rather than per monitor pass -- a position read
        # every fifteen seconds for every leg is a cost paid for a state
        # that changes once.
        await self._mark_pending_entries()
        if restored:
            logger.info("slave=%s restored %d open position(s) across the restart",
                        self.slave_id, restored)

        self._restore_deferred_opens()
        self._restore_deferred_closes()

    def _forget_deferred(self, kind: str, key: tuple) -> None:
        """Drop one held action from disk, given the engine's own key.

        The two queues key differently -- an open by target and month slot,
        a close by symbol -- so the slot comes off the key for an open and
        is zero for a close.
        """
        account, ticket, slave_symbol = key[0], key[1], key[2]
        month_slot = key[3] if kind == deferred_store.OPEN and len(key) > 3 else 0
        deferred_store.delete(self.slave_id, kind, account, ticket,
                              slave_symbol, month_slot)

    def _restore_deferred_opens(self) -> None:
        """Rebuild the held-open queue, re-resolving each route from config.

        The route is re-derived rather than restored from disk, so a config
        edited while the hub was down wins: if the route is gone, so is the
        deferred open. Opening into a route nobody has any more would be
        the copier acting on an instruction that has since been withdrawn.

        Nothing is retried here. The deferral loop owns that, and it
        applies the ceiling on its next pass -- so an entry held past
        `defer_max_seconds` while the hub was down is abandoned loudly
        rather than filled hours late at a price nobody chose. Loud is the
        improvement: before this it was simply lost.
        """
        rows = deferred_store.load_all(self.slave_id, deferred_store.OPEN)
        restored = dropped = 0
        for row in rows:
            route = self._route_for(row.signal, row.slave_symbol, row.month_slot)
            if route is None:
                logger.warning(
                    "slave=%s dropping the deferred open of %s for "
                    "master_ticket=%s: no route to it in this slave's config "
                    "any more",
                    self.slave_id, row.slave_symbol, row.signal.ticket,
                )
                self._forget_deferred(deferred_store.OPEN, row.key)
                dropped += 1
                continue
            self._deferred[row.key] = row.as_item(route=route)
            restored += 1

        if restored or dropped:
            logger.warning(
                "slave=%s restored %d deferred open(s) across the restart "
                "(%d dropped as unrouted); the deferral loop will retry or "
                "abandon each on its next pass",
                self.slave_id, restored, dropped,
            )

    def _route_for(self, signal: Signal, target: str, month_slot: int):
        """The route this signal takes to `target`, as configured NOW.

        Searched across each route's CANDIDATES, not just its head: a leg
        deferred on the third month of a chain has to find its way back to
        that month, and the route's own month_slot describes the first
        candidate only. Returned already narrowed, so the caller gets a
        route that resolves and keys on the contract it was deferred on.
        """
        for route in resolve_routes(self.slave_config, signal):
            for index, (name, slot) in enumerate(route.candidate_slots()):
                if name == target and slot == month_slot:
                    return route.for_candidate(index)
        return None

    def _restore_deferred_closes(self) -> None:
        """Rebuild the held-close queue, re-reading each mapping.

        The mapping comes from the registry rather than from disk: if the
        row is no longer OPEN, something has already resolved this exit --
        reconciliation marking it closed, or a later close that succeeded --
        and retrying would send a closing order for a position that is not
        there. On a netting account that opens a reverse position rather
        than closing anything.
        """
        rows = deferred_store.load_all(self.slave_id, deferred_store.CLOSE)
        restored = dropped = 0
        for row in rows:
            mapping = next(
                (m for m in trade_registry.get_open_mappings(
                    self.slave_id, row.signal.account, row.signal.ticket)
                 if m.slave_symbol == row.slave_symbol),
                None,
            )
            if mapping is None:
                logger.info(
                    "slave=%s dropping the deferred close of %s for "
                    "master_ticket=%s: the registry no longer holds it open, "
                    "so something has already resolved it",
                    self.slave_id, row.slave_symbol, row.signal.ticket,
                )
                self._forget_deferred(deferred_store.CLOSE, row.key)
                dropped += 1
                continue
            self._deferred_closes[row.key] = row.as_item(mapping=mapping)
            restored += 1

        if restored:
            logger.error(
                "slave=%s restored %d deferred close(s) across the restart -- "
                "this slave is STILL HOLDING %d position(s) the master has "
                "exited, and will keep trying to close them",
                self.slave_id, restored, restored,
            )
        if dropped:
            logger.info("slave=%s dropped %d deferred close(s) already resolved",
                        self.slave_id, dropped)

    def start(self) -> None:
        self._consume_task = asyncio.create_task(self._run(), name=f"autonomous-engine-{self.slave_id}")
        self._monitor_task = asyncio.create_task(self._monitor_loop(), name=f"autonomous-monitor-{self.slave_id}")
        self._deferred_task = asyncio.create_task(
            self._deferred_loop(), name=f"autonomous-deferred-{self.slave_id}")
        self._deferred_close_task = asyncio.create_task(
            self._deferred_close_loop(),
            name=f"autonomous-deferred-close-{self.slave_id}")
        # Backgrounded so the hub starts at once; _await_preflight is what
        # keeps a signal from overtaking it.
        self._preflight_task = asyncio.create_task(
            self._preflight_routes(), name=f"autonomous-preflight-{self.slave_id}")

    async def stop(self) -> None:
        """Stop every background task. Bounded, because shutting down must
        not be able to hang.

        `stop_engine` is called from the app's lifespan AND from
        `PATCH /slaves/{id}` and `DELETE /slaves/{id}`, so an unbounded
        wait here is not only a slow shutdown -- it is an API request that
        never answers, and a hub that cannot be restarted cleanly on a VPS
        where IB Gateway forces a restart daily.

        A task that will not stop within the grace period is reported and
        abandoned. That is the right trade: whatever it is doing, it is not
        worth holding every other engine's shutdown behind it.

        This does NOT claim to fix the intermittent CI hang in the suite --
        `asyncio.run()` cancels and awaits leftover tasks itself, so a task
        that ignores cancellation hangs the teardown whether or not this
        waited for it. It removes one way for the hub to hang, not that one.
        """
        tasks = [
            task for task in (
                self._consume_task, self._monitor_task, self._deferred_task,
                self._deferred_close_task, self._preflight_task,
            ) if task is not None
        ]
        # The background fill collectors too. They are cancelled alongside
        # the loops rather than after them: nothing in a fill collector
        # depends on a loop still running, and waiting for the two groups
        # in sequence doubles the worst case for no gain.
        tasks += list(self._fill_tasks)
        if not tasks:
            return

        # Cancel, wait briefly, and ask again -- for as long as the grace
        # period allows. Asking once is not enough: a cancellation that
        # arrives while the task is about to collect a queue item is
        # deferred and then lost, and the task parks on a fresh future
        # nothing has cancelled. See CANCEL_RETRY_SECONDS.
        finished = set()
        pending = set(tasks)
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        rounds = 0
        while pending and time.monotonic() < deadline:
            rounds += 1
            for task in pending:
                task.cancel()
            done, pending = await asyncio.wait(
                pending, timeout=CANCEL_RETRY_SECONDS)
            finished |= done

        for task in finished:
            # Retrieved so a task that died of something other than the
            # cancellation does not surface later as "exception was never
            # retrieved", which arrives with no stack worth reading.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()

        if pending:
            logger.error(
                "slave=%s %d background task(s) did not stop within %.0fs and "
                "have been abandoned: %s. The hub is shutting this engine "
                "down anyway rather than holding everything behind it.",
                self.slave_id, len(pending), STOP_GRACE_SECONDS,
                ", ".join(sorted(t.get_name() for t in pending)),
            )
        elif rounds > 1:
            # Worth a line: it means a cancellation went missing and the
            # retry is what stopped this engine, which is the behaviour the
            # retry exists for and the thing to look at if it ever stops
            # working.
            logger.warning(
                "slave=%s stopped after %d cancellation rounds -- a "
                "cancellation was lost and had to be repeated",
                self.slave_id, rounds,
            )

    async def _emit(self, event_type: str, signal: Optional[Signal] = None, **fields) -> None:
        """Put an event on the bus, stamped with the trade it belongs to.

        `signal=` fills master_ticket, master_account, magic and
        master_symbol from one place. All four identify the trade on the
        Operations hub's side and three of them were missing from every
        event this engine emitted, because each call site passed
        `master_ticket=signal.ticket` and stopped there. `magic` matters
        most here of all: this engine already routes on it, so an event
        without it cannot be attributed to the strategy its own routing
        decision was made from.

        Call sites that hold a key rather than a signal -- the trailing
        monitor, the roll, preflight -- pass the fields they have by hand.
        """
        if not self.events:
            return
        payload: Dict[str, Any] = {"type": event_type, "slave_id": self.slave_id}
        if signal is not None:
            payload.update(
                master_ticket=signal.ticket,
                master_account=signal.account,
                magic=signal.magic,
                master_symbol=signal.symbol,
            )
        payload.update(fields)
        await self.events.emit(payload)

    @staticmethod
    def _elapsed_ms(signal: Signal, at: float) -> int:
        """Milliseconds from the hub first seeing this signal to `at`.

        Measured from `received_at`, the hub's own clock, and never from the
        master EA's `ts`: that is another machine's clock at whole-second
        resolution, and differences against it are mostly skew. Falls back
        to `ts` only for a signal that never went through the bus, which in
        practice means one a test constructed by hand.
        """
        return round((at - (signal.received_at or signal.ts)) * 1000)

    async def _run(self) -> None:
        """Drain this slave's signal queue for the life of the engine.

        THIS LOOP MUST NOT END. It caught only AdapterError, so anything
        else escaped, finished the task, and was never written down:
        asyncio reports an un-retrieved task exception when the task is
        garbage collected, and self._consume_task holds a reference for
        the life of the engine, so it never is. The result is a live
        engine with a dead loop -- connected, reporting healthy, and
        dropping every signal from then on.

        That happened four times on 2026-11-16. Eight signals reached
        mt5-icm-1 and never reached ibkr-paper-1, and nothing anywhere
        said so. A dropped signal is indistinguishable from one that was
        never sent, which is the worst failure mode this system has.

        The background fill-capture task already catches Exception and
        logs it. The consume loop is the place where swallowing is less
        dangerous than crashing, and it was the one place that did not.

        CancelledError is deliberately NOT caught: it inherits from
        BaseException, so shutdown still stops this loop. An engine that
        could not be stopped would be a worse bug than the one this
        fixes.
        """
        while True:
            signal = await self.queue.get()
            # Recorded BEFORE handling, and on every signal including the
            # paused and refused ones: the question this answers is "is
            # this loop alive", not "did it trade".
            self.last_consumed_at = time.time()
            if self.paused:
                logger.debug("slave=%s paused, dropping %s ticket=%s", self.slave_id, signal.action, signal.ticket)
                continue
            if await self.refuse_while_down(signal):
                continue
            try:
                await self._handle(signal)
            except AdapterError as exc:
                logger.error(
                    "slave=%s failed to handle %s ticket=%s: %s",
                    self.slave_id, signal.action, signal.ticket, exc,
                )
                await self._emit(
                    "slave_error", signal=signal, action=signal.action, message=str(exc)
                )
            except Exception as exc:  # noqa: BLE001 - see the docstring
                # Loud, with a stack, and the loop carries on. One signal
                # the handler could not cope with must not take the slave
                # out for the rest of the session.
                logger.exception(
                    "slave=%s UNEXPECTED failure handling %s ticket=%s: %s -- "
                    "the signal is dropped and this slave keeps consuming",
                    self.slave_id, signal.action, signal.ticket, exc,
                )
                try:
                    await self._emit(
                        "slave_error", signal=signal, action=signal.action,
                        message=f"unexpected {type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001
                    # Even the report failing must not end the loop.
                    logger.exception(
                        "slave=%s could not report the failure above",
                        self.slave_id,
                    )

    async def _handle(self, signal: Signal) -> None:
        if signal.action == "MODIFY":
            await self._handle_modify(signal)
            return
        if signal.action == "OPEN":
            await self._handle_open(signal)
            return
        if signal.action == "CLOSE":
            await self._handle_close(signal)
            return

    async def _handle_open(self, signal: Signal) -> None:
        if not is_within_trading_hours():
            logger.info(
                "slave=%s skipping OPEN ticket=%s: outside configured trading hours",
                self.slave_id, signal.ticket,
            )
            await self._emit("trading_hours_blocked", signal=signal)
            return

        routes = resolve_routes(self.slave_config, signal)
        if not routes:
            # Described once and both logged and reported. A signal that
            # routed nowhere is the case where "received" and "copied"
            # legitimately disagree, so the reason has to travel with it
            # rather than live only in this hub's log file.
            refusal = describe_refusal(self.slave_config, signal)
            logger.warning("slave=%s refusing signal ticket=%s: %s",
                           self.slave_id, signal.ticket, refusal)
            await self._emit("signal_unrouted", signal=signal,
                             symbol=signal.symbol, reason=refusal)
            return

        if not signal.atr or signal.atr <= 0:
            logger.error(
                "slave=%s skipping OPEN ticket=%s: no usable master ATR on signal (fxDreema/EA not sending it?)",
                self.slave_id, signal.ticket,
            )
            return
        if signal.sl is None and signal.tp is None:
            logger.error(
                "slave=%s skipping OPEN ticket=%s: master signal has neither SL nor TP to back-calculate from",
                self.slave_id, signal.ticket,
            )
            return

        sl_mult = abs(signal.price - signal.sl) / signal.atr if signal.sl is not None else None
        tp_mult = abs(signal.tp - signal.price) / signal.atr if signal.tp is not None else None

        for route in routes:
            try:
                await self._open_one(signal, route, sl_mult, tp_mult)
            except AdapterError as exc:
                # Deliberately not classified by error text. IBKR's wording
                # for a closed market is not something to pin behaviour on,
                # and the alternative -- dropping anything unrecognised --
                # is the failure this exists to prevent. A genuinely bad
                # order retries until the ceiling and then says so, which is
                # noisier than dropping it and far easier to notice.
                await self._defer_open(signal, route, sl_mult, tp_mult, exc)

    def _risk_account(self, account):
        """The account figures RISK is measured against.

        Returns (summary, reason): a summary to size against, or None and
        the reason this account cannot be sized against at all.

        Margin deliberately does not come through here. What the broker
        holds is held against real equity, so a margin cap measured against
        an inflated figure would believe it had room it does not have --
        which is a margin call rather than an over-sized trade. The
        watchdog's drawdown alert stays on the real figure too: an alert
        about money that is not there is not an alert.
        """
        balance, equity, reason = risk_figures(
            self.slave_config, account.balance or 0.0, account.equity or 0.0)
        if reason is not None:
            return None, reason
        if balance == (account.balance or 0.0) and equity == (account.equity or 0.0):
            # Nothing configured. Hand back the broker's own object rather
            # than a copy of it, so an unconfigured slave is byte for byte
            # what it was before any of this existed.
            return account, None
        return AccountSummary(balance=balance, equity=equity), None

    async def _preflight_routes(self) -> None:
        """Resolve every configured target once, before any signal needs it.

        Reports anything that will not resolve, and BLOCKS anything that
        resolves to a contract whose multiplier disagrees with its spec.
        The asymmetry is the point: an unresolvable target fails loudly at
        signal time anyway, while a wrong contract size is silent and would
        mis-size every position on that instrument.

        Nothing is quoted. Most ETF routes are shut overnight, so quote
        failures here would mean nothing, and holding 35 market-data lines
        at startup is how MES came back empty twice.
        """
        try:
            targets = configured_targets(self.slave_config)
            if not targets:
                return
            blocked, unresolved = {}, []
            for symbol, slot in targets:
                try:
                    info = await self.adapter.resolve_contract(symbol, slot)
                except NotImplementedError:
                    # This adapter has no contract resolution at all, so
                    # there is nothing here to check.
                    return
                except Exception as exc:
                    unresolved.append((symbol, slot, str(exc)[:160]))
                    continue

                spec = get_contract_spec(symbol)
                if spec is None or info.multiplier is None:
                    continue
                if abs(info.multiplier - spec.point_value) > 1e-6:
                    blocked[symbol] = (
                        f"{symbol} resolves to {info.local_symbol} with a "
                        f"multiplier of {info.multiplier:g}, but its spec says "
                        f"{spec.point_value:g} -- every position would be sized "
                        f"by the wrong contract value, so this target is blocked "
                        f"until contract_specs.py and the broker agree"
                    )

            self.blocked_targets = blocked
            for symbol, slot, exc in unresolved:
                logger.error(
                    "slave=%s route target %s (slot %s) will not resolve at the "
                    "broker: %s -- signals to it will be refused; every other "
                    "route still works",
                    self.slave_id, symbol, slot, exc,
                )
                await self._emit("route_unresolved", target=symbol,
                                 slave_symbol=symbol, month_slot=slot,
                                 reason=exc)
            for symbol, reason in blocked.items():
                logger.error("slave=%s %s", self.slave_id, reason)
                await self._emit("route_blocked", target=symbol,
                                 slave_symbol=symbol, reason=reason)
            # Kept, not only logged: the Operations hub reports it per
            # slave, and "12 of 12 targets resolved, at 20:29" is the
            # difference between a slave that is quiet and one whose routes
            # never came up at all.
            self.preflight = {
                "targets": len(targets),
                "resolved": len(targets) - len(unresolved),
                "at": time.time(),
            }
            if not unresolved and not blocked:
                logger.info(
                    "slave=%s preflight: all %d route targets resolve, and "
                    "every multiplier matches its spec",
                    self.slave_id, len(targets),
                )
        finally:
            # Set even on failure. A preflight that died must not be the
            # thing that stops the copier from trading.
            self._preflight_done.set()

    async def _await_preflight(self) -> None:
        """Hold a signal until preflight has had its say, but not for long.

        Without this, a signal arriving in the first seconds after startup
        would be sized before the multiplier check had run -- which is the
        one case the check exists for.
        """
        if self._preflight_done.is_set():
            return
        if self._preflight_task is None:
            # No preflight was ever started, so there is nothing to wait
            # for. Without this, any caller that drives the engine without
            # start() -- a test, or a one-shot replay -- sits out the whole
            # timeout on every single signal.
            return
        try:
            await asyncio.wait_for(self._preflight_done.wait(),
                                   timeout=self.preflight_wait_seconds)
        except asyncio.TimeoutError:
            logger.warning(
                "slave=%s preflight has not finished after %.0fs; sizing "
                "anyway rather than holding the signal any longer",
                self.slave_id, self.preflight_wait_seconds,
            )

    async def _broker_contract_spec(self, symbol: str):
        """A ContractSpec built from what the BROKER says this symbol is.

        For every symbol the static registry does not carry -- which is
        every MT symbol there is. Without one, compute_size treats a lot
        as a single unit of quote currency and oversizes by the contract
        size: 100x on XAUUSD, and five figures on a forex pair.

        Only tick_size and tick_value are used for risk. contract_size is
        deliberately NOT multiplied in: MT's tick value is already per
        one lot, so doing both would reintroduce the same error in the
        other direction.

        volume_min becomes min_size, so rounding happens in the broker's
        own volume steps -- 0.01 lots, not 1.

        Cached per symbol. The spec is a property of the instrument and
        the SYMBOLS round trip is on the signal path, where an extra
        request per candidate is paid on every signal.

        Returns None when the adapter cannot answer, and the caller then
        behaves exactly as it did before this existed. That is the safe
        direction only because the alternative -- guessing a contract
        size -- is how a plausible wrong number survives unnoticed.
        """
        cached = self._broker_specs.get(symbol)
        if cached is not None:
            return cached or None     # False means "asked, cannot answer"

        ask = getattr(self.adapter, "get_symbol_spec", None)
        if ask is None:
            self._broker_specs[symbol] = False
            return None
        try:
            broker = await ask(symbol)
        except (AdapterError, NotImplementedError) as exc:
            logger.warning(
                "slave=%s %s: the broker could not describe this symbol (%s); "
                "sizing falls back to one unit of quote currency per lot, "
                "which is wrong for any contract larger than that",
                self.slave_id, symbol, exc,
            )
            self._broker_specs[symbol] = False
            return None

        tick_size = float(getattr(broker, "tick_size", 0.0) or 0.0)
        tick_value = float(getattr(broker, "tick_value", 0.0) or 0.0)
        if tick_size <= 0 or tick_value <= 0:
            # Refused rather than defaulted. A zero here would divide by
            # zero or size infinitely; a made-up 1.0 is the bug this
            # method exists to fix, wearing a different hat.
            logger.warning(
                "slave=%s %s: broker reports tick_size=%s tick_value=%s, "
                "neither usable for sizing",
                self.slave_id, symbol, tick_size, tick_value,
            )
            self._broker_specs[symbol] = False
            return None

        min_size = float(getattr(broker, "volume_min", 0.0) or 0.0) or 0.01
        spec = ContractSpec(
            symbol=symbol,
            tick_size=tick_size,
            tick_value=tick_value,
            point_value=tick_value / tick_size,
            min_size=min_size,
        )
        logger.info(
            "slave=%s %s sized from the broker's own spec: tick %s = %s, "
            "min volume %s (contract_size %s)",
            self.slave_id, symbol, tick_size, tick_value, min_size,
            getattr(broker, "contract_size", "?"),
        )
        self._broker_specs[symbol] = spec
        return spec

    async def _size_candidate(
        self, signal: Signal, route: Route, target_symbol: str,
        sl_mult: Optional[float], tp_mult: Optional[float],
        has_smaller_alternative: bool = False,
        accounts: Optional[Dict[str, Any]] = None,
    ):
        """Price, measure and size one candidate contract.

        Returns (sized, reason): a dict when this contract can be traded, or
        None plus the reason it cannot. Everything here is per-instrument --
        a back month's own volatility is what its stops have to survive, and
        a smaller contract's lower risk per unit is the entire point of
        offering it as an alternative.
        """
        if accounts is None:
            accounts = {}
        blocked = self.blocked_targets.get(target_symbol)
        if blocked:
            return None, blocked

        atr_period = route.atr_period or self.atr_period
        # Route first, then this slave's per-magic table, then its
        # default. A weekly strategy's stop was measured in weekly ATRs;
        # translating that against a daily ATR would make the stop a fifth
        # of its width and the position several times too large.
        bar_size = resolve_bar_size(self.slave_config, route.bar_size, signal.magic)

        try:
            bars = await self.adapter.get_price_history(
                target_symbol, atr_period, month_slot=route.month_slot,
                bar_size=bar_size)
            slave_atr = compute_atr(bars, atr_period)
        except ValueError as exc:
            # Transient: not enough bars YET is a different thing
            # from a symbol whose bars will never arrive.
            return None, Unavailable(f"no usable ATR ({exc})")
        except AdapterError as exc:
            return None, Unavailable(f"no price history ({exc})")

        try:
            quote = await self.adapter.get_quote(
                target_symbol, month_slot=route.month_slot)
        except AdapterError as exc:
            # INFO, not debug. A market this slave cannot price is not
            # routine: it is the difference between "declined to trade"
            # and "could not", and somebody reading the log afterwards is
            # usually asking exactly that.
            logger.info(
                "slave=%s no quote for %s (%s) -- cannot price the stop, "
                "so this target cannot be sized",
                self.slave_id, target_symbol, exc,
            )
            return None, Unavailable(f"no quote ({exc})")

        traded_direction = route.target_direction or signal.direction
        sign = 1 if traded_direction == "BUY" else -1
        slave_sl = quote - sign * sl_mult * slave_atr if sl_mult is not None else None
        slave_tp = quote + sign * tp_mult * slave_atr if tp_mult is not None else None

        spec = get_contract_spec(target_symbol)
        # ACCOUNT TYPE IS DECIDED BY THE STATIC REGISTRY ALONE, before any
        # broker spec is fetched below. The registry is what says "this is
        # a listed future"; an MT symbol having a contract size does not
        # make the slave's futures account the right one to size against.
        account_type = "futures" if spec else "brokerage"
        if spec is None:
            # THE 100x. Without a spec, compute_size falls back to
            # `risk_per_unit = stop_distance` -- one unit risks one unit of
            # quote currency, which is true for a share and wrong for every
            # MT symbol there is. XAUUSD is 100oz a lot, so a stop 125 wide
            # risks $12,554 per lot and was being read as $125. The D run
            # on 2026-11-15 opened 13.00 lots against the master's 0.13:
            # exactly 100x, exactly the contract size.
            #
            # The figures were already in the hub -- the bridge reports
            # contract_size, tick_size and tick_value per symbol, and
            # MT4Adapter.get_symbol_spec has returned them for a while.
            # Nothing asked. Taken from the BROKER rather than a table
            # because a CFD's contract size is the broker's choice: the
            # same XAUUSD is 100oz at one and 10oz at another, and a table
            # would be a second place to be wrong.
            spec = await self._broker_contract_spec(target_symbol)
        # ONE SNAPSHOT PER SIGNAL, shared by every candidate on the route.
        #
        # This fetched per candidate, and the two IBKR slaves share account
        # DUR314653. On 2026-11-16 the ETF slave's fill landed BETWEEN the
        # GC and MGC lookups and the fallback sized against a balance the
        # first candidate never saw:
        #
        #   D   ETF filled 3,282 UGL a second before  -> MGC 16.5% short
        #   H4  ETF filled 7,646 UGL two seconds before -> MGC 35.1% short
        #   H1  ETF refused, nothing filled            -> MGC 1.0%, exact
        #
        # The shortfall tracked the size of the fill each time. A chain is
        # one decision about one signal, so it has to be priced against one
        # view of the account; candidates differ by instrument, not by when
        # they happened to ask.
        #
        # Keyed by account_type because a chain may mix a futures contract
        # with a brokerage one, and those are genuinely different accounts.
        if account_type in accounts:
            real_account = accounts[account_type]
        else:
            real_account = await self.adapter.get_account_summary(account_type)
            accounts[account_type] = real_account
        account, reason = self._risk_account(real_account)
        if account is None:
            # The broker could not be asked what the account holds. That
            # is a connection problem, not a decision about this trade.
            return None, Unavailable(reason)

        sizing_config = merge_sizing(
            resolve_sizing_config(self.slave_config, target_symbol), route.sizing)
        # What the master actually staked, where the bridge says. Replaces
        # the slave's own percentage rather than multiplying it: the slave
        # copies this strategy's risk, scaled, and a second percentage of
        # its own would be a number to keep in step with the EA by hand.
        sizing_config = apply_master_risk(sizing_config, signal.master_risk_fraction)
        risk_scale = resolve_risk_scale(self.slave_config, route.risk_scale, signal.magic)
        sizing_result = compute_size(
            sizing_config=sizing_config,
            master_lots=signal.lots or 0.0,
            entry_price=quote,
            stop_price=slave_sl,
            account_balance=account.balance,
            account_equity=account.equity,
            contract_spec=spec,
            risk_scale=risk_scale,
            # Only where a smaller contract is next in the list. On the
            # LAST candidate this is None, or a size landing mid-band
            # would step down to nothing and fill nothing at all.
            round_band=(sizing_config.get("round_band")
                        if has_smaller_alternative else None),
            # Wins over round_band where both are set, and the resolver
            # below says so rather than letting a stale band sit in a
            # config looking like it decides something.
            max_risk_error=(sizing_config.get("max_risk_error")
                            if has_smaller_alternative else None),
        )
        if sizing_result.skipped:
            # THE MEASUREMENT, not just the verdict. Each candidate reads
            # its OWN contract's bars -- GCZ6 and MGCZ6 are different
            # instruments -- so a micro's ATR is not exactly a tenth of
            # its parent's, and the step-down target is not exactly ten
            # times. On 2026-11-16 "GC: wants 0.729226 of them" was
            # followed by MGC taking 6 where 7.29 would floor to 7, and
            # nothing in the log could say why. Now it can.
            return None, (
                f"{sizing_result.reason} "
                f"[atr {slave_atr:.4f} on {bar_size or 'default'}, "
                f"stop {abs(quote - slave_sl):.4f}]"
                if slave_sl is not None else sizing_result.reason
            )

        return {
            "symbol": target_symbol, "spec": spec, "atr": slave_atr,
            "atr_period": atr_period, "bar_size": bar_size, "quote": quote,
            "sl": slave_sl, "tp": slave_tp, "direction": traded_direction,
            "sizing_result": sizing_result, "sizing_config": sizing_config,
            # `account` carries the balance_adjustment and is what risk is
            # measured against; `real_account` is the broker's own figure,
            # for margin, which cannot be told a bigger number.
            "account": account, "real_account": real_account,
        }, None

    async def _margin_refusal(self, signal, route, chosen, account) -> Optional["Refusal"]:
        """Would this order push total initial margin past the cap?

        Only asked when a cap is configured, because whatIfOrder is a round
        trip to the broker and most signals do not need one.

        The broker's own initMarginAfter is compared directly, rather than
        adding a change to a figure tracked here: on a netting account what
        is held against a combined position is not the sum of what each leg
        would cost alone, and a cached total would be stale exactly while
        positions were moving.
        """
        # Either key, wherever it is carried -- see resolve_margin_cap.
        cap_pct = resolve_margin_cap(self.slave_config, route.netting)
        if cap_pct is None:
            return None

        try:
            preview = await self.adapter.preview_margin(OrderRequest(
                symbol=chosen["symbol"],
                direction=chosen["direction"],
                size=chosen["sizing_result"].size,
                sl=None, tp=None,
                master_ticket=signal.ticket,
                month_slot=route.month_slot,
            ))
        except NotImplementedError:
            # The adapter cannot do this for any candidate, so trying the
            # rest of the list would be N round trips to the same answer.
            return Refusal(overflowable=False, reason=(
                f"netting.max_margin_pct is set but {type(self.adapter).__name__} "
                f"cannot preview margin, so the cap cannot be enforced"
            ))
        except AdapterError as exc:
            return Refusal(
                overflowable=True,
                reason=f"could not price the margin for {chosen['symbol']}: {exc}")

        after = preview.initial_after
        if after is None:
            return Refusal(overflowable=True, reason=(
                f"the broker gave no post-order margin figure for "
                f"{chosen['symbol']}, so netting.max_margin_pct cannot be enforced"
            ))

        equity = account.equity or account.balance
        if not equity:
            return Refusal(
                overflowable=False,
                reason="no account equity to measure margin against")

        ceiling = equity * float(cap_pct)
        if after > ceiling:
            change = preview.initial_change
            # Capacity at the broker: a cheaper instrument is the point of
            # having a list.
            return Refusal(overflowable=True, reason=(
                f"{chosen['symbol']} x{chosen['sizing_result'].size:g} would take "
                f"initial margin to {after:.0f}"
                + (f" (adding {change:.0f})" if change is not None else "")
                + f", over the {float(cap_pct):.1%} ceiling of {ceiling:.0f}. "
                f"Margin binds before risk does on this instrument."
            ))
        logger.debug(
            "slave=%s %s margin after = %.0f of %.0f allowed",
            self.slave_id, chosen["symbol"], after, ceiling,
        )
        return None

    def _leg_risk(self, pos) -> Optional[float]:
        """What one tracked leg stands to lose if its stop fills.

        None when it cannot be measured -- a leg with no stop has no bounded
        loss, which the caller has to treat as unknown rather than as zero.
        """
        sl, entry, size = pos.get("sl"), pos.get("entry_price"), pos.get("size")
        if sl is None or entry is None or not size:
            return None
        distance = abs(entry - sl)
        spec = get_contract_spec(pos.get("symbol") or "")
        if spec:
            return (distance / spec.tick_size) * spec.tick_value * size
        return distance * size

    def _netting_check(self, signal, route, chosen, account) -> Optional["Refusal"]:
        """Is this leg allowed to stack onto what is already held?

        Returns a refusal reason, or None to proceed. Everything here exists
        because the broker nets: these legs become one position, so the
        limits have to be applied across them rather than one at a time.
        """
        symbol = chosen["symbol"]
        existing = [
            (key, pos) for key, pos in self._positions.items()
            if key[2] == symbol and key[0] == signal.account
        ]
        if not existing:
            return None

        # TWO SCOPES, because the checks below are not asking the same thing.
        #
        # `existing` is every leg on the UNDERLYING, whatever month. That is
        # the right scope for correlated risk: two gold months are one bet,
        # and a budget that ignored this would be no budget at all.
        #
        # `contract` is the legs on THIS contract month, and that is the
        # right scope for anything describing a broker position. March gold
        # and June gold are different contracts: an account can hold both,
        # each with its own stop, and selling one does not touch the other.
        #
        # Both checks used `existing`, so a route listing month_slot 0 and
        # month_slot 1 as successive candidates could never reach the
        # second: the slot-0 leg was counted again while evaluating slot 1,
        # the identical refusal came back, and the engine reported the whole
        # list exhausted -- "nothing tradeable among MGC". The month tier was
        # modelled, configurable, recorded on every position, and dead.
        #
        # Missing month_slot reads as 0. Rows written before the field
        # existed are front-month, and the dangerous direction is to treat
        # an unknown slot as its own contract, where a held leg silently
        # stops blocking anything.
        slot = int(route.month_slot or 0)
        contract = [
            (key, pos) for key, pos in existing
            if int(pos.get("month_slot") or 0) == slot
        ]
        where = f"{symbol} month_slot {slot}"

        policy = route.netting or self.netting_policy

        # --- opposing legs -------------------------------------------------
        if not policy.get("allow_opposing", False):
            held = {pos.get("direction") for _, pos in contract}
            if chosen["direction"] not in held and held:
                # Overflowable, but only down the SAME contract: the next
                # month holds this leg as its own position with its own
                # stop, while the next instrument would simply be where the
                # opposing position got opened instead.
                return Refusal(overflowable=True, same_symbol_only=True, reason=(
                    f"already holding {', '.join(sorted(h or '?' for h in held))} "
                    f"on {where} and this signal is {chosen['direction']}. On a "
                    f"netting account the opposite side does not open a position, "
                    f"it REDUCES the one held -- while this leg would be tracked "
                    f"as {chosen['direction']} with its stop on the wrong side. "
                    f"Set netting.allow_opposing to override."
                ))

        # --- how many may stack -------------------------------------------
        max_legs = policy.get("max_legs")
        same_side = [p for _, p in contract if p.get("direction") == chosen["direction"]]
        if max_legs is not None and len(same_side) >= int(max_legs):
            # Capacity, so the next candidate is exactly the answer: this is
            # the case a second product -- or a second month -- is listed for.
            return Refusal(overflowable=True, reason=(
                f"already holding {len(same_side)} {chosen['direction']} leg(s) on "
                f"{where}, at the netting.max_legs limit of {max_legs}"
            ))

        # --- how much they may risk together ------------------------------
        cap_pct = policy.get("max_aggregate_risk_pct")
        if cap_pct is not None:
            new_risk = self._leg_risk({
                "sl": chosen["sl"], "entry_price": chosen["quote"],
                "size": chosen["sizing_result"].size, "symbol": symbol,
            })
            held_risks = [self._leg_risk(p) for _, p in existing]
            if any(r is None for r in held_risks) or new_risk is None:
                return Refusal(overflowable=False, reason=(
                    f"cannot measure the combined risk on {symbol} -- a leg has no "
                    f"stop, so netting.max_aggregate_risk_pct cannot be enforced"
                ))
            total = sum(held_risks) + new_risk
            capital = capital_base_amount(
                (route.sizing or {}).get("capital_base")
                or self.slave_config.get("sizing", {}).get("capital_base", "balance"),
                account.balance, account.equity, 0.0, 0.0,
            )
            ceiling = capital * float(cap_pct)
            if total > ceiling:
                # OVERFLOWABLE, and the reasoning here was wrong until
                # 2026-11-15. It read the candidate list as an escape hatch:
                # a sibling product on the same underlying is the same bet,
                # so letting a full book fall through to another ticker
                # would defeat the cap while looking like compliance.
                #
                # That misreads what the list is for. A route names several
                # instruments because of ACCESS and CAPACITY, not conviction
                # -- 2-3 futures contracts plus an ETF leg is how a weekly
                # and a daily system stack safely once one book is full, and
                # US margin is running out around the same point anyway. The
                # cap is a bottleneck on one instrument, not a budget for
                # the underlying.
                #
                # It is not an escape hatch, because the next candidate gets
                # its OWN aggregate check against its OWN positions: it can
                # only be taken if that book genuinely has room. What this
                # refuses is stacking past the ceiling on THIS instrument,
                # which is exactly what it still does.
                return Refusal(overflowable=True, reason=(
                    f"{len(existing)} leg(s) already risk {sum(held_risks):.2f} on "
                    f"{symbol}; adding {new_risk:.2f} would make {total:.2f}, over "
                    f"the {float(cap_pct):.2%} aggregate ceiling of {ceiling:.2f}. "
                    f"These net into ONE position on {symbol}, so the limit is across "
                    f"them -- trying the next instrument on this route."
                ))
        return None

    async def _open_one(
        self, signal: Signal, route: Route, sl_mult: Optional[float], tp_mult: Optional[float]
    ) -> None:
        # Candidates in declared order of preference, largest first by
        # convention. Commission is per contract, so one NG is far cheaper
        # than ten MNG for the same exposure -- but only if the account can
        # carry a whole NG, which depends on the account and therefore
        # cannot be settled when the route is written.
        await self._await_preflight()

        # (target, month_slot) pairs: the chain may walk CONTRACT MONTHS as
        # well as instruments, which is the shape a futures route wants --
        # front, next, the one after, and a levered ETF behind all three.
        pairs = route.candidate_slots()
        candidates = [name for name, _ in pairs]
        # One account snapshot for the whole chain -- see _size_candidate.
        accounts: Dict[str, Any] = {}
        rejected = []
        refused = []
        chosen = None
        # Set by a refusal that may only overflow down the same contract.
        restrict_to: Optional[str] = None
        for index, candidate in enumerate(candidates):
            if restrict_to is not None and candidate != restrict_to:
                rejected.append((candidate, (
                    f"not tried: an earlier refusal on {restrict_to} may only "
                    f"move to another contract of {restrict_to}, not to a "
                    f"different instrument")))
                continue
            # The route AS IT APPLIES TO THIS CANDIDATE. Everything from
            # here on -- the contract resolve, the netting scope, the
            # position key, the deferral key -- reads route.month_slot, so
            # narrowing it once here is what makes the walk real.
            cand_route = route.for_candidate(index)
            sized, reason = await self._size_candidate(
                signal, cand_route, candidate, sl_mult, tp_mult,
                # Candidates run largest first by convention, so anything
                # before the last has a smaller one to fall through to.
                has_smaller_alternative=(candidate is not candidates[-1]),
                accounts=accounts)
            if sized is None:
                rejected.append((candidate, reason))
                continue

            # Inside the loop, not after it. A netting or margin refusal is
            # precisely what the next candidate is for: a book already full
            # on BITU is when the overflow product earns its place, and
            # refusing the signal there would throw away the flexibility the
            # list was written to provide.
            refusal = self._netting_check(signal, cand_route, sized, sized["account"])
            if refusal is None:
                refusal = await self._margin_refusal(
                    signal, cand_route, sized, sized["real_account"])
            if refusal is not None:
                rejected.append((candidate, refusal.reason))
                refused.append(refusal.reason)
                if not refusal.overflowable:
                    # A rule rather than a capacity limit. The rest of the
                    # list is not an answer to it, so stop here instead of
                    # finding a different instrument to break it on.
                    break
                if refusal.same_symbol_only:
                    # Narrowed, not stopped. Later months of this contract
                    # are still fair game; a different instrument is not,
                    # and would be the rule broken somewhere else.
                    restrict_to = candidate
                continue

            chosen = sized
            # REBOUND, so the open below uses the candidate's month rather
            # than the entry's. Without this the leg resolves, keys and
            # defers against slot 0 whichever month it actually chose.
            route = cand_route
            break

        if chosen is None:
            # COULD NOT, versus DECLINED. Every candidate failed; if none
            # of them failed on policy and at least one simply could not
            # be priced, this is a signal to hold rather than discard.
            # Raised, not handled here, so it lands in the deferral the
            # route loop already owns -- with its retry schedule, its disk
            # persistence across restarts, and its rule that a master
            # CLOSE drops whatever is still held.
            #
            # `not refused` is deliberately strict: if ANY candidate was
            # turned away by a rule, this keeps the old behaviour rather
            # than retrying a decision on the chance that a sibling
            # instrument starts quoting.
            unavailable = [r for _, r in rejected if isinstance(r, Unavailable)]
            if unavailable and not refused:
                raise AdapterError(
                    "nothing tradeable among %s yet -- %s"
                    % (", ".join(candidates),
                       "; ".join("%s: %s" % r for r in rejected))
                )

            logger.warning(
                "slave=%s skipping OPEN ticket=%s: nothing tradeable among "
                "%s -- %s",
                self.slave_id, signal.ticket, ", ".join(candidates),
                "; ".join("%s: %s" % r for r in rejected),
            )
            if refused:
                # Turned away by POLICY. Kept as its own type because the
                # hub classes it differently: a netting refusal is the
                # system working as configured.
                await self._emit(
                    "netting_refused", signal=signal,
                    slave_symbol=candidates[0], direction=signal.direction,
                    reason="; ".join(refused))
            else:
                # Turned away by CIRCUMSTANCE -- no quote, no history, a
                # size that rounded to nothing. This used to emit nothing
                # at all, so the hub saw a master order with no leg beside
                # it and no reason anywhere: the tab could not tell "this
                # slave declined" from "this slave was never asked".
                #
                # Observed on 2026-11-15: IBKR's usfuture data farm went
                # inactive mid-session and every later ETH signal produced
                # no IBKR leg and no explanation. The copier was behaving
                # correctly and had no way to say so.
                await self._emit(
                    "signal_refused", signal=signal,
                    slave_symbol=candidates[0] if candidates else None,
                    reason="; ".join("%s: %s" % r for r in rejected)
                           or "no route produced a tradeable plan")
            return

        if rejected:
            # "Why did it take MNG today" has to be answerable afterwards.
            logger.info(
                "slave=%s chose %s (atr %.4f, stop %.4f, size %g) over %s -- %s",
                self.slave_id, chosen["symbol"], chosen["atr"],
                abs(chosen["quote"] - chosen["sl"]) if chosen.get("sl") is not None else 0.0,
                chosen["sizing_result"].size,
                ", ".join(c for c, _ in rejected),
                "; ".join("%s: %s" % r for r in rejected),
            )

        target_symbol = chosen["symbol"]
        spec = chosen["spec"]
        slave_atr = chosen["atr"]
        atr_period = chosen["atr_period"]
        bar_size = chosen["bar_size"]
        quote = chosen["quote"]
        slave_sl, slave_tp = chosen["sl"], chosen["tp"]
        traded_direction = chosen["direction"]
        sizing_result = chosen["sizing_result"]

        # Per target rather than per signal: one master signal can fan out
        # to several instruments on this slave, and a repeat must re-open
        # none of the ones that already exist without blocking any that
        # genuinely did not open. See the note in CopyEngine for why a
        # repeat reaches the engines at all.
        already = [
            m for m in trade_registry.get_open_mappings(
                self.slave_id, signal.account, signal.ticket)
            if m.slave_symbol == target_symbol
        ]
        if already:
            logger.warning(
                "slave=%s already holding %s for master_ticket=%s as slave_ticket=%s, "
                "ignoring a repeat OPEN",
                self.slave_id, target_symbol, signal.ticket, already[0].slave_ticket,
            )
            await self._emit("duplicate_open_ignored", signal=signal,
                             slave_symbol=target_symbol, slave_ticket=already[0].slave_ticket)
            return

        limit_price = None
        if route.order_type == "limit":
            # Price through the quote in the direction that gets filled: up
            # for a buy, down for a sell. The offset is deliberately applied
            # to the live quote rather than to the master's price -- the two
            # instruments are unrelated, and in an evening book the quote is
            # the only thing that says what is actually tradeable.
            through = 1 + route.limit_offset_pct if traded_direction == "BUY" \
                else 1 - route.limit_offset_pct
            limit_price = quote * through

        order = OrderRequest(
            symbol=target_symbol,
            direction=traded_direction,
            size=sizing_result.size,
            order_ref=order_ref(signal.account, signal.ticket, target_symbol),
            sl=slave_sl,
            tp=slave_tp,
            master_ticket=signal.ticket,
            month_slot=route.month_slot,
            order_type=route.order_type,
            limit_price=limit_price,
            outside_rth=route.outside_rth,
            limit_offset_pct=route.limit_offset_pct,
            # Only the ENTRY carries these. A contract roll below builds its
            # own OrderRequest and deliberately does not: a roll is a market
            # order on a futures contract, where the session the ETF legs
            # need to outlive does not apply.
            tif=route.tif,
            entry_timeout=route.entry_timeout,
            good_till=route.good_till,
            broker_brackets=route.broker_brackets,
            # Place this entry in slices over a window instead of in one
            # print. One position comes out of it either way.
            #
            # RESOLVED HERE, not left to the adapter's own default. The
            # adapter reads entry_split_slices once, in its constructor,
            # at hub startup -- while PATCH /slaves/{id} live-updates
            # self.slave_config. So a slave-level split set through the
            # UI saved cleanly, showed on the card as "entries split into
            # 3 over 5s", and did nothing at all until the next restart.
            #
            # Measured on 2026-11-17: five routes with their own override
            # split, and ETHUSD -- which had none and was relying on the
            # slave's -- placed 831 MET in a single order.
            #
            # A route still wins over the slave, and 0 on a route is
            # still an opt-out rather than "no opinion", so `is not None`
            # does the choosing rather than truthiness.
            split_slices=(
                route.split_slices if route.split_slices is not None
                else self.slave_config.get("entry_split_slices")),
            split_interval=(
                route.split_interval if route.split_interval is not None
                else self.slave_config.get("entry_split_interval")),
        )
        if (route.split_slices or route.split_interval) and not getattr(
                self.adapter, "supports_order_split", False):
            # Said once, here, rather than left as a config key that looks
            # live and does nothing. The fields travel on every
            # OrderRequest and only the IBKR adapter acts on them.
            logger.warning(
                "slave=%s route %s asks to split its entry, but the %s adapter "
                "places one order per entry -- the whole size goes out at once",
                self.slave_id, target_symbol, type(self.adapter).__name__,
            )
        requested_at = time.time()
        result = await self.adapter.open(order)
        filled_at = time.time()
        # master_price is the master's own entry on its own instrument, so
        # for this engine it is context rather than a slippage reference:
        # the slave is trading a different contract at a different price
        # scale. The comparable figure is slave_price against `quote`, the
        # level the stops were sized from, which is stored on the position.
        trade_registry.record_open(
            self.slave_id, signal.account, signal.ticket, target_symbol, result.slave_ticket,
            master_price=signal.price,
            slave_price=result.price,
            slave_lots=sizing_result.size,
            requested_at=requested_at,
            filled_at=filled_at,
            broker_order_id=result.broker_order_id,
            broker_order_ref=result.broker_order_ref,
        )
        if result.price is None:
            # The broker hasn't reported a fill yet. Collect it in the
            # background: this is the leg variance capture exists to
            # measure, so a NULL here is the measurement being lost.
            self._capture_fill("entry", signal.account, signal.ticket,
                               target_symbol, result.slave_ticket)

        # Pin the concrete contract. Slot numbers shift under you when the
        # front month rolls; an expiry doesn't, and the roll needs to know
        # exactly what it's moving from.
        try:
            info = await self.adapter.resolve_contract(target_symbol, route.month_slot)
            contract_id, contract_local, contract_expiry = (
                info.contract_id, info.local_symbol, info.expiry)
        except NotImplementedError:
            contract_id = contract_local = contract_expiry = None

        key = (signal.account, signal.ticket, target_symbol)
        self._positions[key] = {
            "slave_ticket": result.slave_ticket,
            # Carried so aggregate risk can be measured across netted legs
            # without having to reconstruct which symbol a key belongs to.
            "symbol": target_symbol,
            "entry_price": quote,
            "direction": traded_direction,
            "atr": slave_atr,
            "sl": slave_sl,
            "tp": slave_tp,
            "breakeven_done": False,
            "size": sizing_result.size,
            "month_slot": route.month_slot,
            # per-route overrides, falling back to the slave's defaults
            "risk_config": route.risk_management or self.risk_config,
            "contract_id": contract_id,
            "contract_local": contract_local,
            "contract_expiry": contract_expiry,
            # kept so a roll can re-derive stops on the new contract's own ATR
            # rather than carrying absolute prices across a calendar spread
            "sl_mult": sl_mult,
            "tp_mult": tp_mult,
            "atr_period": atr_period,
            "bar_size": bar_size,
            "direction": traded_direction,
            "sl_order_id": result.sl_order_id,
            "tp_order_id": result.tp_order_id,
        }
        position_store.save(
            self.slave_id, signal.account, signal.ticket, target_symbol, self._positions[key]
        )
        placed = result.lots if result.lots is not None else sizing_result.size
        # ON THE SLICE COUNT, not on whether two floats differ. This asked
        # `placed != sizing_result.size`, and on 2026-11-16 an MT5 leg
        # sized 0.8200000000000001 was opened at 0.82 -- a difference of
        # one ULP -- so the engine announced "the rest in slices" on an
        # adapter that places one order per entry and has no slices to
        # send. The adapter is what knows, and it says so.
        if (result.slices or 1) > 1:
            # A split entry: this much is at the broker and the rest is on
            # a schedule. Said here because this is the line a reader
            # checks the size against, and it used to report the intention.
            logger.info(
                "slave=%s opened %s master_ticket=%s -> slave_ticket=%s size=%s "
                "of an intended %s, the rest in slices, sl=%s tp=%s",
                self.slave_id, target_symbol, signal.ticket, result.slave_ticket,
                placed, sizing_result.size, slave_sl, slave_tp,
            )
        else:
            logger.info(
                "slave=%s opened %s master_ticket=%s -> slave_ticket=%s size=%s sl=%s tp=%s",
                self.slave_id, target_symbol, signal.ticket, result.slave_ticket, placed, slave_sl, slave_tp,
            )
        if route.month_slot:
            logger.info("slave=%s   (magic=%s -> month_slot=%s)", self.slave_id, signal.magic, route.month_slot)
        await self._emit(
            "slave_open",
            signal=signal,
            slave_symbol=target_symbol,
            slave_ticket=result.slave_ticket,
            # What actually went on, where the broker says so.
            # THE POSITION's size, which `legs` below says how many
            # broker orders it is being assembled from. Deliberately not
            # result.lots: that is the FIRST SLICE of a split entry, and
            # size paired with legs has to describe one thing -- "15
            # contracts in 3 orders", not "5 contracts in 3 orders".
            #
            # What actually ended up on is the leg ROW, which record_fill
            # corrects to the aggregate across slices and stamps with
            # entry_slices. Three readers, three questions: the log says
            # what went out now, this event says what was placed, the row
            # says how it finished.
            size=sizing_result.size,
            # The sizing engine's own sentence. It names the mode, the stop
            # distance, the capital it measured and the size that came out,
            # which is the whole of "why is this leg this big".
            sizing=sizing_result.reason,
            # The level the order aimed at: the limit where one was placed,
            # otherwise the quote the stops were sized from. NOT the
            # master's price -- this is a different instrument on a
            # different price scale, so the master's entry is context, not
            # a slippage reference.
            requested_price=limit_price if limit_price is not None else quote,
            fill_price=result.price,
            sl=slave_sl,
            tp=slave_tp,
            # One broker order per leg -- or N, for an entry the splitter
            # is spreading over a window. This field was written for that
            # case before the splitter existed ("a size that had to be
            # split across several would be reported as the number it
            # became"), so it is filled in rather than added to.
            #
            # The PLANNED count. A CLOSE arriving mid-window calls off the
            # slices still to come, and what actually went out is on the
            # leg row as entry_slices.
            legs=result.slices or 1,
            # The BROKER's own ids, not the client-side handle. IBKR's
            # slave_ticket is TWS's order number and appears in no
            # statement: joining on it matched 0 of 109 rows on
            # 2026-11-13. Anything downstream reconciling a leg against a
            # broker's own records needs these two instead.
            broker_order_id=result.broker_order_id,
            broker_order_ref=result.broker_order_ref,
            latency_ms=round((filled_at - requested_at) * 1000),
            signal_to_fill_ms=self._elapsed_ms(signal, filled_at),
        )

    async def _handle_modify(self, signal: Signal) -> None:
        """Re-derive this leg's stops from the master's new levels.

        Mirror mode copies the master's absolute SL/TP. This engine cannot:
        the slave is a different instrument at a different price scale, so
        a gold CFD stop of 3937 is meaningless on a GC contract. What does
        carry across is the *risk distance* measured in ATR multiples --
        exactly the translation _handle_open() performs -- so a master
        widening its stop from 1.5 to 3.0 ATR widens this leg by the same
        factor against this instrument's own ATR.

        The multiples are recomputed from the master's own entry price and
        ATR, both of which ride on every signal, rather than from the ones
        captured at open. That way a master whose ATR has moved since entry
        still describes its *current* intent.
        """
        if not self.follow_master_modify:
            logger.debug(
                "slave=%s ignoring MODIFY for ticket=%s (follow_master_modify is off)",
                self.slave_id, signal.ticket,
            )
            return

        if not signal.atr or signal.atr <= 0 or signal.price is None:
            # Without the master's ATR there is no multiple to carry across,
            # and guessing one would move a real stop on a real position.
            logger.warning(
                "slave=%s cannot follow MODIFY for ticket=%s: master sent atr=%s price=%s",
                self.slave_id, signal.ticket, signal.atr, signal.price,
            )
            return

        # SIGNED, unlike _handle_open(). At open a stop is always on the
        # losing side so its absolute distance is unambiguous, but a MODIFY
        # is usually the master moving its stop toward -- and then past --
        # breakeven. Taking abs() there would read a stop 15 points ABOVE a
        # long's entry as one 15 points below it, and push this leg's stop
        # the wrong way at the exact moment the master was protecting profit.
        m = 1 if signal.direction == "BUY" else -1
        sl_mult = m * (signal.price - signal.sl) / signal.atr if signal.sl is not None else None
        tp_mult = m * (signal.tp - signal.price) / signal.atr if signal.tp is not None else None

        matched = [
            (key, pos) for key, pos in self._positions.items()
            if key[0] == signal.account and key[1] == signal.ticket
        ]
        if not matched:
            logger.warning(
                "slave=%s MODIFY for unknown master_ticket=%s (never opened here?)",
                self.slave_id, signal.ticket,
            )
            return

        for key, pos in matched:
            target_symbol = key[2]
            sign = 1 if pos["direction"] == "BUY" else -1
            entry, slave_atr = pos["entry_price"], pos["atr"]

            slave_sl = entry - sign * sl_mult * slave_atr if sl_mult is not None else None
            slave_tp = entry + sign * tp_mult * slave_atr if tp_mult is not None else None

            try:
                await self.adapter.modify(pos["slave_ticket"], slave_sl, slave_tp)
            except AdapterError as exc:
                logger.error(
                    "slave=%s could not follow MODIFY on %s slave_ticket=%s: %s",
                    self.slave_id, target_symbol, pos["slave_ticket"], exc,
                )
                continue

            pos.update({"sl": slave_sl, "tp": slave_tp,
                        "sl_mult": sl_mult, "tp_mult": tp_mult})
            position_store.save(
                self.slave_id, signal.account, signal.ticket, target_symbol, pos
            )

            logger.info(
                "slave=%s followed MODIFY on %s slave_ticket=%s -> sl=%s tp=%s "
                "(%.4f/%.4f ATR of its own instrument)",
                self.slave_id, target_symbol, pos["slave_ticket"], slave_sl, slave_tp,
                sl_mult or 0.0, tp_mult or 0.0,
            )
            await self._emit(
                "slave_modify",
                signal=signal,
                slave_symbol=target_symbol,
                slave_ticket=pos["slave_ticket"],
                sl=slave_sl,
                tp=slave_tp,
                legs_moved=1,
            )

    async def _defer_open(self, signal, route, sl_mult, tp_mult, exc) -> None:
        """Hold an open the broker refused, to try again shortly."""
        if not self.defer_enabled:
            logger.error(
                "slave=%s could not open %s for master_ticket=%s: %s",
                self.slave_id, route.target, signal.ticket, exc,
            )
            await self._emit("slave_error", signal=signal,
                             action="OPEN", message=str(exc))
            return

        key = (signal.account, signal.ticket, route.target, route.month_slot)
        if key in self._deferred:
            return

        now = time.time()
        self._deferred[key] = {
            "signal": signal, "route": route, "sl_mult": sl_mult, "tp_mult": tp_mult,
            "first_at": now, "next_at": now + self.defer_retry_seconds,
            "attempts": 1, "last_error": str(exc),
        }
        # To disk as well as to memory. A halt lasts an hour and Gateway
        # restarts daily, so "the hub was restarted while this was held" is
        # an ordinary Tuesday rather than a corner case.
        deferred_store.save(self.slave_id, deferred_store.OPEN, signal,
                            route.target, self._deferred[key],
                            month_slot=route.month_slot)
        logger.warning(
            "slave=%s deferring %s for master_ticket=%s, retrying every %ss for up "
            "to %ss: %s",
            self.slave_id, route.target, signal.ticket,
            self.defer_retry_seconds, self.defer_max_seconds, exc,
        )
        await self._emit("open_deferred", signal=signal,
                         slave_symbol=route.target, reason=str(exc),
                         retry_every_s=self.defer_retry_seconds)

    async def _deferred_loop(self) -> None:
        """Retry held opens until the broker takes them, or time runs out.

        Each retry re-runs the whole of _open_one(), so the contract is
        re-priced and re-sized against live data at the moment it actually
        fills -- not against whatever could be read during the halt. What
        carries over from the original signal is the master's intent: the
        ATR multiple its stop represented.

        These live in memory. A hub restart mid-halt loses them, which is
        the honest limit of this: it narrows a daily certainty to a rare
        coincidence rather than removing the failure outright.
        """
        while True:
            await asyncio.sleep(self.defer_poll_seconds)
            if not self._deferred:
                continue
            if not self.session_up:
                # Nothing to gain from retrying into a dead session; the
                # watchdog is rebuilding it and the ceiling still applies.
                continue

            now = time.time()
            for key, item in list(self._deferred.items()):
                if now < item["next_at"]:
                    continue

                if now - item["first_at"] > self.defer_max_seconds:
                    del self._deferred[key]
                    self._forget_deferred(deferred_store.OPEN, key)
                    await self._abandon_deferred(key, item)
                    continue

                item["attempts"] += 1
                try:
                    await self._open_one(item["signal"], item["route"],
                                         item["sl_mult"], item["tp_mult"])
                except AdapterError as exc:
                    item["last_error"] = str(exc)
                    item["next_at"] = now + self.defer_retry_seconds
                    # Rewritten on every attempt, so a restart resumes the
                    # retry schedule instead of starting the clock again --
                    # which would extend the ceiling past what was
                    # configured, one restart at a time.
                    deferred_store.save(
                        self.slave_id, deferred_store.OPEN, item["signal"],
                        item["route"].target, item,
                        month_slot=item["route"].month_slot)
                    continue

                del self._deferred[key]
                self._forget_deferred(deferred_store.OPEN, key)
                waited = now - item["first_at"]
                logger.info(
                    "slave=%s opened deferred %s for master_ticket=%s after %.0fs "
                    "and %d attempt(s)",
                    self.slave_id, key[2], key[1], waited, item["attempts"],
                )
                await self._emit("deferred_open_filled", signal=item["signal"],
                                 slave_symbol=key[2], waited_seconds=round(waited),
                                 attempts=item["attempts"])

    async def _abandon_deferred(self, key, item) -> None:
        """Give up, loudly. The master is in this trade and this leg is not."""
        msg = (
            f"Slave {self.slave_id} never opened {key[2]} for master_ticket={key[1]} "
            f"after {self.defer_max_seconds}s and {item['attempts']} attempts. The "
            f"master IS in this trade and this leg is NOT -- check it by hand. "
            f"Last error: {item['last_error']}"
        )
        logger.error(msg)
        await self._emit("deferred_open_abandoned", signal=item["signal"],
                         slave_symbol=key[2], attempts=item["attempts"],
                         reason=item["last_error"], message=item["last_error"],
                         waited_seconds=round(self.defer_max_seconds))
        if self.notifier:
            await self.notifier.notify(
                "deferred_open_abandoned", msg, slave_id=self.slave_id,
                master_ticket=key[1], slave_symbol=key[2],
            )

    def _cancel_deferred(self, account: str, master_ticket: int) -> int:
        """Drop held opens for a ticket the master has already closed.

        Without this a deferred entry outlives the trade it belongs to and
        opens a position the master is no longer in -- the copier putting on
        risk entirely by itself, which is worse than the missed fill it was
        trying to avoid.
        """
        stale = [k for k in self._deferred if k[0] == account and k[1] == master_ticket]
        for k in stale:
            del self._deferred[k]
        # Dropped from disk by ticket rather than per key: a restart must
        # not resurrect an entry for a trade the master has already closed,
        # which is the copier putting on risk entirely by itself.
        deferred_store.delete_for_ticket(self.slave_id, account, master_ticket)
        return len(stale)

    async def _abandon_unfilled_entry(self, account: str, master_ticket: int,
                                      slave_symbol: str, slave_ticket: int) -> None:
        """An entry that never filled leaves nothing behind.

        Every copy of the position has to go: the broker's own order and its
        protective legs, this engine's in-memory position, the position_store
        row that would restore it across a restart, and the registry's OPEN
        status. Miss any one and a later MODIFY or CLOSE acts on a position
        that does not exist -- or a stranded GTC stop opens one.
        """
        abandon = getattr(self.adapter, "abandon_unfilled_entry", None)
        if abandon is None:
            return
        try:
            price, size = await abandon(slave_ticket)
        except Exception:
            logger.exception(
                "slave=%s failed cancelling the unfilled entry for slave_ticket=%s; "
                "CHECK THE BROKER BY HAND -- a stranded protective leg can open a "
                "position on its own", self.slave_id, slave_ticket,
            )
            return

        if price is not None:
            # It filled in the gap. The position stands; just record it.
            trade_registry.record_fill(
                self.slave_id, account, master_ticket, slave_symbol,
                slave_price=price, slave_lots=size, filled_at=time.time(),
            )
            return

        key = (account, master_ticket, slave_symbol)
        self._positions.pop(key, None)
        position_store.delete(self.slave_id, account, master_ticket, slave_symbol)
        if not trade_registry.record_entry_cancelled(
                self.slave_id, account, master_ticket, slave_symbol):
            # Already reported. _handle_close reaches this for an entry
            # the master closed before it filled, and the background
            # fill-capture task reaches it again when its own wait runs
            # out -- on UGL 1193 those were 30 seconds apart, and the
            # second one raised the alert and sent the notification a
            # second time for one event.
            #
            # The cleanup above still runs: it is idempotent, and the
            # first path through may have been the one that did not get
            # as far as the position_store row.
            logger.debug(
                "slave=%s unfilled entry for master_ticket=%s was already "
                "reported; not raising it twice",
                self.slave_id, master_ticket,
            )
            return

        msg = (
            f"Slave {self.slave_id} never filled {slave_symbol} for "
            f"master_ticket={master_ticket}; the order and its protective legs "
            f"have been cancelled. The master IS in this trade and this leg is "
            f"NOT."
        )
        logger.error(msg)
        await self._emit("entry_unfilled", master_account=account,
                         master_ticket=master_ticket,
                         slave_symbol=slave_symbol, slave_ticket=slave_ticket)
        if self.notifier:
            await self.notifier.notify(
                "entry_unfilled", msg, slave_id=self.slave_id,
                master_ticket=master_ticket, slave_symbol=slave_symbol,
            )

    def _capture_fill(self, which: str, account: str, master_ticket: int,
                      slave_symbol: str, slave_ticket: int) -> None:
        """Collect a fill in the background and write it into the registry.

        Runs off the signal path on purpose. The alternative -- waiting for
        the fill inside open()/close() -- delays every later signal for this
        slave behind the broker, including the MODIFY and CLOSE of the very
        ticket being opened.

        A fill that never arrives simply leaves the column NULL, which the
        registry already treats as "not captured".
        """
        awaiter = getattr(self.adapter, f"await_{which}_fill", None)
        if awaiter is None:
            return  # adapter reports fills synchronously; nothing to collect

        async def run() -> None:
            try:
                price, size = await awaiter(slave_ticket)
            except Exception:
                logger.exception(
                    "slave=%s failed collecting the %s fill for slave_ticket=%s",
                    self.slave_id, which, slave_ticket,
                )
                return
            # HOW the entry arrived, which only the adapter knows and
            # only this moment can record: one order or several over a
            # window. A split entry is one position with one size by
            # design, which is also what made it invisible -- nothing on
            # any screen said whether 33 MGC came in one print or three.
            slices = None
            slice_detail = None
            if which == "entry":
                counter = getattr(self.adapter, "entry_slices_placed", None)
                if counter is not None:
                    slices = counter(slave_ticket)
                detail = getattr(self.adapter, "entry_slice_detail", None)
                if detail is not None:
                    slice_detail = detail(slave_ticket)
            if price is None:
                if which == "entry":
                    # Not just "no price captured": there is no position, and
                    # a live order plus two GTC legs are still sitting at the
                    # broker.
                    await self._abandon_unfilled_entry(
                        account, master_ticket, slave_symbol, slave_ticket)
                else:
                    # NOR IS THIS. The row was marked CLOSED when the
                    # closing order was accepted, so a close that never
                    # fills leaves this hub saying flat over a position the
                    # broker still holds -- unmanaged, because nothing
                    # trails or re-closes a row that reads CLOSED.
                    await self._exit_never_filled(
                        account, master_ticket, slave_symbol, slave_ticket)
                return
            if which == "entry":
                # It filled, so it is a position now. Cleared here rather
                # than left to the next restart, so trailing resumes within
                # this run.
                for pos in self._positions.values():
                    if pos.get("slave_ticket") == slave_ticket:
                        pos.pop("entry_pending", None)
                trade_registry.record_fill(
                    self.slave_id, account, master_ticket, slave_symbol,
                    slave_price=price, slave_lots=size, filled_at=time.time(),
                    entry_slices=slices,
                )
                # Only when there was more than one. A single slice is an
                # ordinary entry and its "slice" is the position itself,
                # already recorded above.
                if slices and slices > 1:
                    trade_registry.record_entry_slices(
                        self.slave_id, account, master_ticket, slave_symbol,
                        slave_ticket, slice_detail)
            else:
                trade_registry.record_close(
                    self.slave_id, account, master_ticket, slave_symbol,
                    slave_close_price=price,
                )
            logger.info(
                "slave=%s %s fill for %s slave_ticket=%s: %s @ %s",
                self.slave_id, which, slave_symbol, slave_ticket, size, price,
            )

        task = asyncio.create_task(
            run(), name=f"fill-{which}-{self.slave_id}-{slave_ticket}")
        self._fill_tasks.add(task)
        task.add_done_callback(self._fill_tasks.discard)

    async def _exit_never_filled(self, account: str, master_ticket: int,
                                 slave_symbol: str, slave_ticket: int) -> None:
        """A close that was accepted and never filled.

        The registry row already says CLOSED -- _finish_close marks it when
        the adapter accepts the order, before any fill -- so this is the
        one moment that can say the hub and the broker disagree. It used to
        `return` here, on the reasoning that an uncaptured fill "simply
        leaves the column NULL". For an ENTRY that is true. For an exit it
        is a live position nobody is managing.

        Measured 2026-11-18, ETHT on ibkr-etf-1: the close was sent at
        19:51 ET as a DAY market order with outsideRth unset, and IBKR
        answered warning 399 -- "your order will not be placed at the
        exchange until 2026-11-19 09:30:00 US/Eastern". Status
        PreSubmitted, filled 0 of 789. The engine logged "closed deferred
        ETHT after 93109s and 1055 attempt(s)", marked the row CLOSED with
        a null close price, and said nothing further. 789 shares, no stop,
        nothing watching.

        DELIBERATELY PLACES NOTHING. The closing order is usually still
        live -- that is the whole reason it has not filled -- and a second
        one would sell a position twice at tomorrow's open. The fix for
        the silence is not another order; it is saying so.
        """
        logger.error(
            "slave=%s EXIT NEVER FILLED for %s slave_ticket=%s "
            "(master_ticket=%s): the closing order was accepted but filled "
            "nothing, and the registry row already says CLOSED. THE POSITION "
            "IS STILL OPEN AT THE BROKER and nothing in this hub is managing "
            "it -- check the order by hand. Outside regular hours an exit "
            "rests until the next open rather than failing, which is what "
            "this usually is",
            self.slave_id, slave_symbol, slave_ticket, master_ticket,
        )
        await self._emit(
            "exit_never_filled",
            slave_symbol=slave_symbol,
            slave_ticket=slave_ticket,
            master_account=account,
            master_ticket=master_ticket,
        )

    async def _defer_close(self, signal, mapping, exc) -> None:
        """Hold an exit the broker refused, to execute at the next open.

        Deliberately does NOT touch the position or the registry row. Until
        the close succeeds this slave really is still in the trade, and
        anything that says otherwise would hide a live position from
        reconciliation.
        """
        if not self.defer_close_enabled:
            logger.error(
                "slave=%s could not close %s slave_ticket=%s: %s",
                self.slave_id, mapping.slave_symbol, mapping.slave_ticket, exc,
            )
            await self._emit("slave_error", signal=signal,
                             action="CLOSE", message=str(exc))
            return

        key = (signal.account, signal.ticket, mapping.slave_symbol)
        if key in self._deferred_closes:
            return

        now = time.time()
        self._deferred_closes[key] = {
            "signal": signal, "mapping": mapping, "first_at": now,
            "next_at": now + self.defer_close_retry_seconds,
            "attempts": 1, "last_error": str(exc),
        }
        # The one that matters most. This waits up to 72 hours by default,
        # because a Friday evening exit legitimately waits for Monday --
        # and losing it leaves this slave holding a position the master has
        # exited, which reconciliation cannot find either: the registry
        # says OPEN and the broker agrees.
        deferred_store.save(self.slave_id, deferred_store.CLOSE, signal,
                            mapping.slave_symbol, self._deferred_closes[key])
        logger.warning(
            "slave=%s deferring the close of %s slave_ticket=%s -- STILL HOLDING "
            "a position the master has exited. Retrying every %ss for up to %ss: %s",
            self.slave_id, mapping.slave_symbol, mapping.slave_ticket,
            self.defer_close_retry_seconds, self.defer_close_max_seconds, exc,
        )
        await self._emit("close_deferred", signal=signal,
                         slave_symbol=mapping.slave_symbol,
                         slave_ticket=mapping.slave_ticket, reason=str(exc),
                         retry_every_s=self.defer_close_retry_seconds)

    async def _deferred_close_loop(self) -> None:
        """Retry held exits until the broker takes them.

        Each attempt goes back through adapter.close(), which re-prices a
        limit exit from a live quote -- so a close that waits for the open is
        priced at the open, not at a quote from hours earlier.

        These live in memory. A hub restart mid-wait loses them, and the
        position is then found by reconciliation against the broker rather
        than by this loop, which is the honest limit of it.
        """
        while True:
            await asyncio.sleep(self.defer_close_poll_seconds)
            if not self._deferred_closes:
                continue
            if not self.session_up:
                continue

            now = time.time()
            for key, item in list(self._deferred_closes.items()):
                if now < item["next_at"]:
                    continue

                signal, mapping = item["signal"], item["mapping"]
                if now - item["first_at"] > self.defer_close_max_seconds:
                    del self._deferred_closes[key]
                    self._forget_deferred(deferred_store.CLOSE, key)
                    await self._abandon_deferred_close(key, item)
                    continue

                item["attempts"] += 1
                try:
                    slave_close = await self.adapter.close(mapping.slave_ticket)
                except EntryNeverFilled as exc:
                    # The entry was cancelled in the meantime, so there is
                    # nothing to exit after all.
                    del self._deferred_closes[key]
                    self._forget_deferred(deferred_store.CLOSE, key)
                    logger.warning("slave=%s %s", self.slave_id, exc)
                    self._finish_close(signal, mapping, cancelled=True)
                    continue
                except AdapterError as exc:
                    item["last_error"] = str(exc)
                    item["next_at"] = now + self.defer_close_retry_seconds
                    deferred_store.save(
                        self.slave_id, deferred_store.CLOSE, signal,
                        mapping.slave_symbol, item)
                    logger.warning(
                        "slave=%s still cannot close %s slave_ticket=%s "
                        "(attempt %d, holding for %.0fs): %s",
                        self.slave_id, mapping.slave_symbol, mapping.slave_ticket,
                        item["attempts"], now - item["first_at"], exc,
                    )
                    continue

                del self._deferred_closes[key]
                self._forget_deferred(deferred_store.CLOSE, key)
                waited = now - item["first_at"]
                logger.info(
                    "slave=%s closed deferred %s slave_ticket=%s after %.0fs and "
                    "%d attempt(s)",
                    self.slave_id, mapping.slave_symbol, mapping.slave_ticket,
                    waited, item["attempts"],
                )
                self._finish_close(signal, mapping, slave_close=slave_close)
                await self._emit("deferred_close_filled",
                                 signal=signal,
                                 slave_symbol=mapping.slave_symbol,
                                 slave_ticket=mapping.slave_ticket,
                                 fill_price=slave_close,
                                 waited_seconds=round(waited))
                if slave_close is None:
                    self._capture_fill("exit", signal.account, signal.ticket,
                                       mapping.slave_symbol, mapping.slave_ticket)

    async def _abandon_deferred_close(self, key, item) -> None:
        """Give up, loudly, and leave every record in place.

        The position is still open as far as this hub knows, and that is the
        truth: nothing has closed it. Tidying the records away here would
        turn a position someone has to deal with into one nobody can see.
        """
        msg = (
            f"Slave {self.slave_id} NEVER CLOSED {key[2]} for master_ticket={key[1]} "
            f"after {self.defer_close_max_seconds}s and {item['attempts']} attempts. "
            f"The master is OUT of this trade and this slave is STILL IN IT -- "
            f"close it by hand. Last error: {item['last_error']}"
        )
        logger.error(msg)
        await self._emit("deferred_close_abandoned", signal=item["signal"],
                         slave_symbol=key[2], attempts=item["attempts"],
                         reason=item["last_error"], message=item["last_error"],
                         waited_seconds=round(self.defer_close_max_seconds))
        if self.notifier:
            await self.notifier.notify(
                "deferred_close_abandoned", msg, slave_id=self.slave_id,
                master_ticket=key[1], slave_symbol=key[2],
            )

    def _finish_close(self, signal, mapping, slave_close=None, cancelled=False) -> None:
        """Write down a close that actually happened, and forget the position."""
        if cancelled:
            trade_registry.record_entry_cancelled(
                self.slave_id, signal.account, signal.ticket, mapping.slave_symbol)
        else:
            trade_registry.record_close(
                self.slave_id, signal.account, signal.ticket, mapping.slave_symbol,
                master_close_price=signal.price or None,
                slave_close_price=slave_close,
            )
        self._positions.pop(
            (signal.account, signal.ticket, mapping.slave_symbol), None)
        position_store.delete(
            self.slave_id, signal.account, signal.ticket, mapping.slave_symbol)

    async def _handle_close(self, signal: Signal) -> None:
        dropped = self._cancel_deferred(signal.account, signal.ticket)
        if dropped:
            logger.warning(
                "slave=%s master closed ticket=%s before %d deferred open(s) could "
                "fill; dropping them rather than opening into a closed trade",
                self.slave_id, signal.ticket, dropped,
            )
            await self._emit("deferred_open_cancelled", signal=signal,
                             dropped=dropped,
                             reason=f"the master closed this ticket before "
                                    f"{dropped} deferred open(s) could fill")

        mappings = trade_registry.get_open_mappings(self.slave_id, signal.account, signal.ticket)
        if not mappings:
            logger.warning(
                "slave=%s CLOSE for unknown master_ticket=%s (never opened here?)", self.slave_id, signal.ticket
            )
            return
        for mapping in mappings:
            requested_at = time.time()
            try:
                slave_close = await self.adapter.close(mapping.slave_ticket)
            except EntryNeverFilled as exc:
                # The adapter has already cancelled the order and its legs.
                # Recorded as CANCELLED, not CLOSED: "never existed" and
                # "closed without a captured price" have to stay apart, or
                # reconciliation cannot tell a missed fill from a missing
                # measurement.
                logger.warning("slave=%s %s", self.slave_id, exc)
                trade_registry.record_entry_cancelled(
                    self.slave_id, signal.account, signal.ticket, mapping.slave_symbol)
                self._positions.pop(
                    (signal.account, signal.ticket, mapping.slave_symbol), None)
                position_store.delete(
                    self.slave_id, signal.account, signal.ticket, mapping.slave_symbol)
                await self._emit("entry_unfilled", signal=signal,
                                 slave_symbol=mapping.slave_symbol,
                                 slave_ticket=mapping.slave_ticket)
                continue
            except AdapterError as exc:
                # Held, not dropped -- and nothing about the position or its
                # row is changed, because until this succeeds the slave
                # really is still in the trade.
                await self._defer_close(signal, mapping, exc)
                continue
            trade_registry.record_close(
                self.slave_id, signal.account, signal.ticket, mapping.slave_symbol,
                # 0 means the EA could not determine the exit; recorded as
                # "not captured" rather than as a price of zero.
                master_close_price=signal.price or None,
                slave_close_price=slave_close,
            )
            if slave_close is None:
                self._capture_fill("exit", signal.account, signal.ticket,
                                   mapping.slave_symbol, mapping.slave_ticket)
            self._positions.pop((signal.account, signal.ticket, mapping.slave_symbol), None)
            position_store.delete(
                self.slave_id, signal.account, signal.ticket, mapping.slave_symbol
            )
            logger.info(
                "slave=%s closed %s slave_ticket=%s (master closed)",
                self.slave_id, mapping.slave_symbol, mapping.slave_ticket,
            )
            await self._emit(
                "slave_close",
                signal=signal,
                slave_symbol=mapping.slave_symbol,
                slave_ticket=mapping.slave_ticket,
                fill_price=slave_close,
                latency_ms=round((time.time() - requested_at) * 1000),
            )
            if self.notifier:
                await self.notifier.notify(
                    "trade_close",
                    f"Slave {self.slave_id} closed {mapping.slave_symbol} (slave_ticket={mapping.slave_ticket})",
                    slave_id=self.slave_id,
                    master_ticket=signal.ticket,
                    slave_symbol=mapping.slave_symbol,
                    slave_ticket=mapping.slave_ticket,
                )

    async def _monitor_loop(self) -> None:
        interval = self.risk_config.get("poll_interval_seconds", 15)
        while True:
            await asyncio.sleep(interval)

            # Every check below needs the broker, so there is nothing to do
            # with a dead session but wait for the watchdog to rebuild it.
            # Skipping is also what keeps the task alive: a risk check
            # against a disconnected adapter raises AssertionError, which
            # isn't an AdapterError, so it would escape the handlers below
            # and end this task for the life of the process -- taking every
            # position's trailing stop with it, silently, and not coming
            # back when the session does.
            if not self.session_up:
                logger.debug("slave=%s broker session down, skipping monitor pass", self.slave_id)
                continue

            for key, pos in list(self._positions.items()):
                try:
                    await self._check_risk(key, pos)
                except AdapterError as exc:
                    logger.error("slave=%s risk check failed for %s: %s", self.slave_id, key, exc)
                except Exception:
                    # Belt and braces for the same failure mode: one bad
                    # position must not cost every other position its stop.
                    logger.exception("slave=%s risk check raised for %s", self.slave_id, key)
            try:
                await self._check_rolls()
            except AdapterError as exc:
                logger.error("slave=%s roll check failed: %s", self.slave_id, exc)
            except Exception:
                logger.exception("slave=%s roll check raised", self.slave_id)

    async def _check_rolls(self) -> None:
        """Coordinated per-symbol roll sweep, outermost expiry first.

        The trigger is evaluated once per symbol on the FRONT month, not per
        position. When the front is dying every position for that symbol has
        to shift together -- rolling only the front one would land it on the
        month the next strategy still holds, and on a netting account they'd
        merge.
        """
        if not self.roll_config.get("enabled", False) or not self._positions:
            return

        interval = float(self.roll_config.get("check_interval_seconds", 3600))
        now = time.time()
        if now - self._last_roll_check < interval:
            return
        self._last_roll_check = now

        by_symbol: Dict[str, list] = {}
        for key, pos in self._positions.items():
            if pos.get("contract_id") is not None:
                by_symbol.setdefault(key[2], []).append((key, pos))

        min_ratio = float(self.roll_config.get("min_volume_ratio", 1.0))
        days_before = self.roll_config.get("days_before_expiry")
        if not days_before and not self._warned_no_backstop:
            # Once per process per slave, not once per sweep. The gap is
            # worth naming and not worth repeating hourly.
            self._warned_no_backstop = True
            logger.warning(
                "slave=%s contract roll has no days_before_expiry backstop: if "
                "volume figures stop arriving nothing will roll, and a position "
                "held to expiry is settled by the broker",
                self.slave_id,
            )
        today = dt.datetime.now(dt.timezone.utc).date()

        for symbol, items in by_symbol.items():
            try:
                front = await self.adapter.get_contract_volume(symbol, month_slot=0)
                nxt = await self.adapter.get_contract_volume(symbol, month_slot=1)
            except NotImplementedError:
                # NOT `continue` any more. An adapter with no volume support
                # used to mean this symbol could never roll at all -- the
                # exact case the backstop exists for -- so the volume
                # trigger simply declines below and the calendar decides.
                front = nxt = None

            decision = volume_crossover(front, nxt, min_ratio)
            if not decision.should_roll:
                # The nearest expiry among the positions actually held: that
                # is the contract with delivery on it, and the sweep moves
                # the whole ladder together anyway.
                expiries = [p.get("contract_expiry") for _, p in items
                            if p.get("contract_expiry")]
                backstop = expiry_backstop(
                    min(expiries) if expiries else None, today, days_before)
                if backstop.should_roll:
                    logger.warning(
                        "slave=%s roll check %s: %s -- rolling on the backstop "
                        "instead (%s)",
                        self.slave_id, symbol, decision.reason, backstop.reason,
                    )
                    decision = backstop
            logger.info("slave=%s roll check %s: %s", self.slave_id, symbol, decision.reason)
            if not decision.should_roll:
                continue

            for key, pos in roll_sequence(items):
                try:
                    await self._roll_one(key, pos, decision.reason)
                except AdapterError as exc:
                    # Stop the sweep: a half-rolled symbol is recoverable, but
                    # continuing would move the next position into the contract
                    # this one failed to vacate.
                    logger.error(
                        "slave=%s roll failed for %s (%s) -- halting this symbol's sweep: %s",
                        self.slave_id, symbol, pos.get("contract_local"), exc,
                    )
                    break

    async def _roll_one(self, key: Tuple[str, int, str], pos: dict, reason: str) -> None:
        master_account, master_ticket, symbol = key
        nxt = await self.adapter.next_contract_after(symbol, pos["contract_id"])
        if nxt is None:
            logger.error(
                "slave=%s cannot roll %s %s: no liquid contract beyond it",
                self.slave_id, symbol, pos.get("contract_local"),
            )
            return

        old_local = pos.get("contract_local")
        old_ticket = pos["slave_ticket"]

        # Stops are re-derived on the new contract's own ATR rather than
        # carried across. The calendar spread is real money (GCZ6 4051.6 vs
        # GCJ7 4118.5), so an absolute level transplanted between contracts is
        # simply wrong, and shift errors would compound over repeated rolls.
        # Whatever period measured this position at entry, not whatever
        # the slave's default happens to be now.
        roll_atr_period = pos.get("atr_period") or self.atr_period
        bars = await self.adapter.get_price_history(
            symbol, roll_atr_period, contract_id=nxt.contract_id,
            bar_size=pos.get("bar_size"),
        )
        try:
            new_atr = compute_atr(bars, roll_atr_period)
        except ValueError as exc:
            logger.error("slave=%s not rolling %s: %s", self.slave_id, symbol, exc)
            return
        quote = await self.adapter.get_quote(symbol, contract_id=nxt.contract_id)

        sign = 1 if pos["direction"] == "BUY" else -1
        sl_mult, tp_mult = pos.get("sl_mult"), pos.get("tp_mult")
        new_sl = quote - sign * sl_mult * new_atr if sl_mult is not None else None
        new_tp = quote + sign * tp_mult * new_atr if tp_mult is not None else None
        # NO BREAKEVEN OVERRIDE. This used to read:
        #
        #     if pos.get("breakeven_done") and ...:
        #         new_sl = quote
        #
        # meaning to keep a position's earned protection -- "on the new
        # contract breakeven is the new entry, not the old price". It is
        # internally consistent and it produces a ZERO-WIDTH STOP. For a
        # BUY, new_sl is quote - sl_mult * atr, always below quote, so the
        # guard was always true and the stop landed exactly at the market
        # it had just been opened at. Measured on GCZ6 -> GCG7: stop 4118.5
        # against an entry of 4118.5, where the unprotected path gave
        # 4073.5, a correct 1.5 x ATR away. Any adverse tick closes it.
        #
        # The population it hit is the worst one: breakeven_done is only
        # set once a position has moved far enough in its favour to earn
        # it, so this fired on precisely the long-held winners that a
        # weekly system rides through several expiries.
        #
        # There is nothing left to protect, which is the part the override
        # missed. `close(old_ticket)` below REALISES the gain -- the roll
        # is a close and a re-open, not a transfer -- so the new position
        # starts at zero P&L with no cushion. A fresh position with a
        # fresh entry needs a real stop distance, and breakeven_done has
        # to be cleared with it, or the trailing monitor would trail from
        # a high-water mark belonging to a position that no longer exists.
        #
        # What is NOT preserved, deliberately: the strategy's sense of
        # riding a protected winner. That cushion was banked in cash at
        # the close, and pretending it still guards the new leg is what
        # produced a stop that could not survive one tick.

        await self.adapter.close(old_ticket)
        order = OrderRequest(
            symbol=symbol,
            direction=pos["direction"],
            size=pos["size"],
            sl=new_sl,
            tp=new_tp,
            master_ticket=master_ticket,
            contract_id=nxt.contract_id,
        )
        result = await self.adapter.open(order)

        trade_registry.record_open(
            self.slave_id, master_account, master_ticket, symbol, result.slave_ticket,
            # The roll replaces the order, so the broker's id for this leg
            # changes with it. Left behind, the registry would reconcile
            # against an order that no longer exists.
            broker_order_id=result.broker_order_id,
            broker_order_ref=result.broker_order_ref,
        )
        pos.update({
            "slave_ticket": result.slave_ticket,
            "entry_price": quote,
            # Cleared with the entry it belonged to. The new leg is at zero
            # P&L, so it has not earned a free stop yet -- and leaving this
            # set would have the trailing monitor work from the old leg's
            # high-water mark. It is set again by the monitor once the new
            # position moves far enough on its own.
            "breakeven_done": False,
            "atr": new_atr,
            "sl": new_sl,
            "tp": new_tp,
            "contract_id": nxt.contract_id,
            "contract_local": nxt.local_symbol,
            "contract_expiry": nxt.expiry,
            "sl_order_id": result.sl_order_id,
            "tp_order_id": result.tp_order_id,
        })
        position_store.save(self.slave_id, master_account, master_ticket, symbol, pos)

        logger.info(
            "slave=%s rolled %s %s -> %s: slave_ticket %s -> %s, sl=%s tp=%s (%s)",
            self.slave_id, symbol, old_local, nxt.local_symbol,
            old_ticket, result.slave_ticket, new_sl, new_tp, reason,
        )
        await self._emit(
            "contract_roll",
            master_account=master_account,
            master_ticket=master_ticket,
            slave_symbol=symbol,
            from_contract=old_local,
            to_contract=nxt.local_symbol,
            slave_ticket=result.slave_ticket,
            sl=new_sl,
            tp=new_tp,
        )
        if self.notifier:
            await self.notifier.notify(
                "contract_roll",
                f"Slave {self.slave_id} rolled {symbol} {old_local} -> {nxt.local_symbol}",
                slave_id=self.slave_id,
                master_ticket=master_ticket,
                from_contract=old_local,
                to_contract=nxt.local_symbol,
            )

    async def _mark_pending_entries(self) -> None:
        """Flag restored positions whose entry is still working.

        reconcile_slave now leaves such a row OPEN with its state intact,
        which is what keeps a later CLOSE able to find the leg. The cost
        is that restore() loads a position the broker does not hold yet,
        and the trailing monitor must not act on one.

        Conservative on every failure: an entry that cannot be confirmed
        filled is treated as pending, because declining to move a stop is
        recoverable and moving the wrong one is not.
        """
        if not self._positions:
            return
        read_orders = getattr(self.adapter, "get_working_orders", None)
        if read_orders is None:
            return      # the broker's entries never rest; nothing to mark
        try:
            working = await read_orders()
        except NotImplementedError:
            return
        except Exception as exc:  # noqa: BLE001 -- any adapter or socket fault
            logger.warning(
                "slave=%s could not read working orders at restore (%s) -- "
                "trailing is held off for every restored position until the "
                "next restart, rather than risk moving a stop for an entry "
                "that never filled",
                self.slave_id, exc,
            )
            for pos in self._positions.values():
                pos["entry_pending"] = True
            return

        refs = {str(o.order_ref) for o in working if o.order_ref}
        symbols = {o.symbol for o in working if o.symbol}
        held = 0
        for key, pos in self._positions.items():
            master_account, master_ticket, slave_symbol = key
            ref = order_ref(master_account, master_ticket, slave_symbol)
            if ref in refs or slave_symbol in symbols:
                pos["entry_pending"] = True
                held += 1
        if held:
            logger.warning(
                "slave=%s %d restored position(s) still have an unfilled entry "
                "at the broker -- tracked so a CLOSE reaches them, but not "
                "trailed until the fill is seen",
                self.slave_id, held,
            )

    async def _check_risk(self, key: Tuple[str, int, str], pos: dict) -> None:
        _master_account, _master_ticket, target_symbol = key

        # The entry has not filled, so there is no position to protect.
        # Moving a stop here would act on whatever sl_order_id happens to
        # hold -- None on an unbracketed route, a live order on a
        # bracketed one.
        if pos.get("entry_pending"):
            return

        quote = await self.adapter.get_quote(target_symbol, month_slot=pos.get("month_slot", 0))
        sign = 1 if pos["direction"] == "BUY" else -1
        favorable_move = sign * (quote - pos["entry_price"])
        atr = pos["atr"]

        risk_config = pos.get("risk_config") or self.risk_config
        be_trigger_atr = risk_config.get("breakeven_trigger_atr")
        trailing_atr = risk_config.get("trailing_atr")

        new_sl = pos["sl"]

        if be_trigger_atr and not pos["breakeven_done"] and favorable_move >= be_trigger_atr * atr:
            new_sl = pos["entry_price"]
            pos["breakeven_done"] = True

        if trailing_atr and pos["breakeven_done"]:
            candidate_sl = quote - sign * trailing_atr * atr
            if new_sl is None or sign * (candidate_sl - new_sl) > 0:
                new_sl = candidate_sl

        if new_sl is not None and new_sl != pos["sl"]:
            await self.adapter.modify(pos["slave_ticket"], new_sl, pos["tp"])
            pos["sl"] = new_sl
            position_store.save(self.slave_id, key[0], key[1], target_symbol, pos)
            logger.info(
                "slave=%s trailing %s slave_ticket=%s -> sl=%s",
                self.slave_id, target_symbol, pos["slave_ticket"], new_sl,
            )
            await self._emit(
                "slave_modify",
                # No signal here: the trailing monitor moved this stop on
                # its own, so there is no master action to attribute it to
                # and `magic` is genuinely unknown rather than dropped.
                master_account=key[0],
                master_ticket=key[1],
                slave_symbol=target_symbol,
                slave_ticket=pos["slave_ticket"],
                sl=new_sl,
                tp=pos["tp"],
                legs_moved=1,
            )
