import asyncio
import contextlib
import logging
from typing import List, Optional, Union

from app import magic_filter
from app.adapters import create_adapter
from app.autonomous_copy_engine import AutonomousCopyEngine
from app.config import settings
from app.copy_engine import CopyEngine
from app.events import EventBus
from app.notifier import Notifier
from app.reconciliation import reconcile_slave
from app.signal_bus import SignalBus
from app.slaves import SlaveConfig
from app.watchdog import SlaveWatchdog

logger = logging.getLogger(__name__)

Engine = Union[CopyEngine, AutonomousCopyEngine]


def account_types_for(slave: SlaveConfig) -> List[Optional[str]]:
    return ["futures", "brokerage"] if slave.broker_type == "schwab" else [None]


async def start_engine_for_slave(slave: SlaveConfig, bus: SignalBus, events: EventBus, notifier: Notifier) -> Engine:
    """Builds the adapter + Copy Engine for a slave, reconciles the Trade
    Registry against the broker's live positions, starts a connectivity/
    drawdown watchdog, and starts the engine running.

    Shared by hub startup (one call per enabled slave) and the POST /slaves
    route, so a new slave added through the UI starts copying immediately
    without a hub restart.
    """
    # Read first, before a broker connection exists to be left dangling:
    # an unreadable magic selection has to stop this slave, and stopping it
    # a step later would mean doing so with a live adapter in hand.
    takes = magic_filter.parse(slave.config)

    adapter = create_adapter(slave)
    await adapter.connect()

    account_types = account_types_for(slave)
    await reconcile_slave(slave.id, adapter, account_types, events)

    queue = bus.register_slave(slave.id, takes)

    mode = slave.config.get("mode", "mirror")
    engine: Engine
    if mode == "autonomous":
        engine = AutonomousCopyEngine(
            slave.id, adapter, queue, slave.config, paused=slave.paused, events=events, notifier=notifier
        )
    else:
        engine = CopyEngine(slave.id, adapter, queue, slave.config,
                            paused=slave.paused, events=events, notifier=notifier)

    async def recover_session() -> None:
        """Re-run this slave's startup path after its broker session died.

        Deliberately the same three steps in the same order as above --
        connect, reconcile, restore -- rather than a bare reconnect. Order
        matters: reconcile marks registry rows CLOSED (and drops their
        position_store entries) for anything the broker no longer holds, so
        restore then rebuilds only what is genuinely still open. A position
        stopped out while the session was down would otherwise come back as
        live state, and the trailing monitor would place a stop for
        something the broker doesn't hold -- which on a flat account opens a
        position rather than protecting one.
        """
        await adapter.disconnect()
        await adapter.connect()
        await reconcile_slave(slave.id, adapter, account_types, events)
        if hasattr(engine, "restore"):
            await engine.restore()

    watchdog = SlaveWatchdog(
        slave.id,
        adapter,
        events,
        notifier,
        account_types=account_types,
        poll_interval=settings.watchdog_poll_interval_seconds,
        drawdown_alert_pct=settings.drawdown_alert_pct,
        is_paused=lambda: engine.paused,
        # Only adapters holding a stateful session need rebuilding; MT4 and
        # Schwab recover through their own next call, so leave them exactly
        # as they were.
        recover=recover_session if adapter.requires_session_recovery else None,
        on_session_state=engine.set_session_up,
        recovery_max_attempts=settings.session_recovery_max_attempts,
        recovery_base_delay=settings.session_recovery_base_delay,
        recovery_max_delay=settings.session_recovery_max_delay,
    )
    if hasattr(engine, "restore"):
        await engine.restore()

    watchdog.start()
    engine.watchdog = watchdog  # type: ignore[attr-defined]

    engine.start()
    logger.info("%s engine started for slave=%s (%s)", mode, slave.id, slave.broker_type)
    return engine


async def start_engines(
    slaves: List[SlaveConfig], bus: SignalBus, events: EventBus, notifier: Notifier,
    failed: Optional[List[SlaveConfig]] = None,
) -> List[Engine]:
    """Start every enabled slave, surviving the ones that cannot start.

    One unreachable broker must not stop the hub. This ran as a bare list
    comprehension, so a single adapter raising at connect -- IB Gateway not
    up yet, an MT4 terminal not launched -- aborted startup entirely and
    took every other slave's copying down with it, including ones whose
    brokers were perfectly fine.

    That is not a rare case on a VPS: the hub and IB Gateway both start at
    boot and the hub routinely wins the race, and Gateway's forced daily
    restart hands it the same situation every day.

    A slave that fails here is loud rather than silent -- it keeps showing in
    GET /status, because that reads the slave table rather than this list, so
    it appears as present and disconnected rather than quietly vanishing.

    `failed` collects the ones that did not start, for StartupRetry to keep
    trying. Passed in rather than returned because the return value is a
    list of engines that callers already unpack as one.
    """
    engines: List[Engine] = []
    for slave in slaves:
        try:
            engines.append(await start_engine_for_slave(slave, bus, events, notifier))
        except Exception as exc:
            if failed is not None:
                failed.append(slave)
            logger.exception("slave=%s failed to start; the hub is running WITHOUT it", slave.id)
            # With the reason. A slave that is simply absent from the hub's
            # stream looks the same as one that was never configured, and
            # the reason is the only thing that says which.
            await events.emit({
                "type": "slave_start_failed", "slave_id": slave.id,
                "message": str(exc) or type(exc).__name__,
            })
            await notifier.notify(
                "slave_start_failed",
                f"Slave {slave.id} did not start and is NOT copying -- check the hub log",
                slave_id=slave.id,
            )
    return engines


class StartupRetry:
    """Keeps trying the slaves whose brokers were not up when the hub was.

    start_engines() already survives an unreachable broker, which was the
    fix for one dead IBKR session stopping the MT4 and MT5 legs too. What
    it did not do is ever try again: the slave was logged, reported, and
    then left out until somebody restarted the hub. On 2026-11-30 that was
    both IBKR accounts, because IB Gateway was simply not open yet --

        21:14:22  ZMQ receiver bound
        21:14:26  ibkr-paper-1 failed to start; running WITHOUT it
                  ConnectionRefusedError [10061] ('127.0.0.1', 4002)

    -- and PATCH /slaves cannot recover it, because broker connection
    details are read when the adapter is built.

    UNBOUNDED, deliberately. The case this exists for is a machine coming
    up unattended, where the hub routinely beats IB Gateway and nobody is
    watching to notice. A retry budget would expire in the small hours and
    leave the account blind until morning, which is the outcome being
    fixed rather than a safer version of it.

    Appends to the SAME list the API reads, which is how POST /slaves
    already adds engines after startup, so a late arrival shows up in
    /status and is torn down with the rest at shutdown.
    """

    def __init__(
        self,
        pending: List[SlaveConfig],
        engines: List[Engine],
        bus: SignalBus,
        events: EventBus,
        notifier: Notifier,
        interval: float = 60.0,
    ) -> None:
        self.pending = list(pending)
        self.engines = engines
        self.bus = bus
        self.events = events
        self.notifier = notifier
        self.interval = interval
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self.interval <= 0 or not self.pending:
            return
        logger.info(
            "startup retry armed for %d slave(s) every %.0fs: %s",
            len(self.pending), self.interval,
            ", ".join(s.id for s in self.pending),
        )
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        # Reasons are remembered so the same failure is not logged every
        # minute for hours. A CHANGE in the reason is worth saying.
        said: dict = {}
        while self.pending:
            await asyncio.sleep(self.interval)
            for slave in list(self.pending):
                if any(e.slave_id == slave.id for e in self.engines):
                    # Started by something else in the meantime -- POST
                    # /slaves, or an operator re-adding it. Not ours.
                    self.pending.remove(slave)
                    said.pop(slave.id, None)
                    continue
                try:
                    engine = await start_engine_for_slave(
                        slave, self.bus, self.events, self.notifier)
                except Exception as exc:
                    reason = str(exc) or type(exc).__name__
                    if said.get(slave.id) != reason:
                        said[slave.id] = reason
                        logger.warning(
                            "slave=%s still will not start, retrying every %.0fs: %s",
                            slave.id, self.interval, reason)
                    continue
                self.pending.remove(slave)
                said.pop(slave.id, None)
                self.engines.append(engine)
                logger.warning(
                    "slave=%s started on retry and is copying again", slave.id)
                await self.events.emit({
                    "type": "slave_started_late", "slave_id": slave.id,
                    "message": "broker became reachable and the engine started",
                })
                await self.notifier.notify(
                    "slave_started_late",
                    f"Slave {slave.id} reconnected and is copying again",
                    slave_id=slave.id,
                )


async def stop_engine(engine: Engine, bus: SignalBus) -> None:
    watchdog: Optional[SlaveWatchdog] = getattr(engine, "watchdog", None)
    if watchdog is not None:
        await watchdog.stop()
    await engine.stop()
    await engine.adapter.disconnect()
    bus.unregister_slave(engine.slave_id)
    logger.info("engine stopped for slave=%s", engine.slave_id)
