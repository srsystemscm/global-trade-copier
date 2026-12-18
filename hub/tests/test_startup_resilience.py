"""One unreachable broker must not stop the hub.

Slave startup was a bare list comprehension, so a single adapter raising at
connect aborted the whole thing. That is not a rare case on a VPS: the hub
and IB Gateway both start at boot and the hub routinely wins the race, and
Gateway's forced daily restart presents the same situation every day. The
cost of getting it wrong is that a dead IBKR session stops the MT4 and MT5
legs copying too.
"""
import asyncio

from app import engine_manager
from app.events import EventBus
from app.notifier import Notifier
from app.signal_bus import SignalBus
from app.slaves import SlaveConfig


def _slave(sid):
    return SlaveConfig(id=sid, name=sid, broker_type="mt4", enabled=True,
                       paused=False, config={"host": "127.0.0.1", "port": 1})


class _RecordingNotifier(Notifier):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def notify(self, kind, message, **fields):
        self.sent.append((kind, message))


def _run(monkeypatch, failing):
    started = []
    events = []

    async def fake_start(slave, bus, ev, notifier):
        if slave.id in failing:
            raise ConnectionRefusedError(f"{slave.id} broker is down")
        started.append(slave.id)
        return object()

    monkeypatch.setattr(engine_manager, "start_engine_for_slave", fake_start)

    bus_ = SignalBus()
    ev_bus = EventBus()

    async def capture(e):
        events.append(e)

    ev_bus.emit = capture  # type: ignore[assignment]
    notifier = _RecordingNotifier()

    engines = asyncio.run(engine_manager.start_engines(
        [_slave("mt5-icm-1"), _slave("ibkr-paper-1"), _slave("mt4-demo-1")],
        bus_, ev_bus, notifier))
    return engines, started, events, notifier


def test_the_other_slaves_still_start(monkeypatch):
    engines, started, _, _ = _run(monkeypatch, failing={"ibkr-paper-1"})
    assert started == ["mt5-icm-1", "mt4-demo-1"]
    assert len(engines) == 2, "a failed slave left a hole in the engine list"


def test_the_failure_is_loud(monkeypatch):
    """Silently carrying on would be worse than failing: the operator would
    believe a slave is copying when it is not."""
    _, _, events, notifier = _run(monkeypatch, failing={"ibkr-paper-1"})

    assert any(e["type"] == "slave_start_failed" and e["slave_id"] == "ibkr-paper-1"
               for e in events)
    assert any(kind == "slave_start_failed" for kind, _ in notifier.sent)


def test_every_slave_failing_still_leaves_a_running_hub(monkeypatch):
    """The hub itself must come up -- the dashboard, the master's signal
    intake and the registry are all still useful, and a slave can be fixed
    and resumed without a restart."""
    engines, started, _, _ = _run(
        monkeypatch, failing={"mt5-icm-1", "ibkr-paper-1", "mt4-demo-1"})
    assert engines == [] and started == []


def test_a_healthy_fleet_is_unaffected(monkeypatch):
    engines, started, events, notifier = _run(monkeypatch, failing=set())
    assert len(engines) == 3
    assert not [e for e in events if e["type"] == "slave_start_failed"]
    assert notifier.sent == []


def test_the_failed_slaves_are_handed_to_the_retry(monkeypatch):
    """The join between the two halves. Collected through an out-param
    because the return value is a list of engines callers already unpack."""
    started = []

    async def fake_start(slave, bus, ev, notifier):
        if slave.id == "ibkr-paper-1":
            raise ConnectionRefusedError("gateway is down")
        started.append(slave.id)
        return object()

    monkeypatch.setattr(engine_manager, "start_engine_for_slave", fake_start)
    ev_bus = EventBus()

    async def capture(e):
        return None

    ev_bus.emit = capture  # type: ignore[assignment]
    unstarted = []
    asyncio.run(engine_manager.start_engines(
        [_slave("mt5-icm-1"), _slave("ibkr-paper-1")],
        SignalBus(), ev_bus, _RecordingNotifier(), failed=unstarted))
    assert [s.id for s in unstarted] == ["ibkr-paper-1"]


def test_collecting_failures_is_optional(monkeypatch):
    """Every existing caller passes nothing, and must keep working."""
    async def fake_start(slave, bus, ev, notifier):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(engine_manager, "start_engine_for_slave", fake_start)
    ev_bus = EventBus()

    async def capture(e):
        return None

    ev_bus.emit = capture  # type: ignore[assignment]
    engines = asyncio.run(engine_manager.start_engines(
        [_slave("ibkr-paper-1")], SignalBus(), ev_bus, _RecordingNotifier()))
    assert engines == []


# --- and then it keeps trying -------------------------------------------
#
# Surviving an unreachable broker was only half of it. The slave was
# logged, reported, and then left out until somebody restarted the hub.
# Seen on 2026-11-30 with IB Gateway simply not open yet:
#
#     21:14:22  ZMQ receiver bound
#     21:14:26  ibkr-paper-1 failed to start; running WITHOUT it
#               ConnectionRefusedError [10061] ('127.0.0.1', 4002)
#
# Both IBKR accounts sat out until the hub was restarted by hand, and
# PATCH /slaves cannot recover one because the connection details are
# read when the adapter is built.


class _Engine:
    def __init__(self, slave_id):
        self.slave_id = slave_id


def _retry(monkeypatch, *, fails_then_works=None, always_fails=()):
    """A StartupRetry whose starts are scripted, and whose sleep returns at
    once so the test does not wait on a real interval."""
    attempts = {}

    async def fake_start(slave, bus, ev, notifier):
        attempts[slave.id] = attempts.get(slave.id, 0) + 1
        if slave.id in always_fails:
            raise ConnectionRefusedError(f"{slave.id} broker is still down")
        need = (fails_then_works or {}).get(slave.id, 0)
        if attempts[slave.id] <= need:
            raise ConnectionRefusedError(f"{slave.id} broker is down")
        return _Engine(slave.id)

    monkeypatch.setattr(engine_manager, "start_engine_for_slave", fake_start)

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        # Give the loop a bounded number of passes, then let it end by
        # cancellation rather than spinning forever in the test.
        if len(slept) > 8:
            raise asyncio.CancelledError

    monkeypatch.setattr(engine_manager.asyncio, "sleep", fake_sleep)
    return attempts, slept


def _drive(pending, engines, monkeypatch, **script):
    attempts, slept = _retry(monkeypatch, **script)
    ev_bus = EventBus()
    emitted = []

    async def capture(e):
        emitted.append(e)

    ev_bus.emit = capture  # type: ignore[assignment]
    notifier = _RecordingNotifier()
    r = engine_manager.StartupRetry(
        pending, engines, SignalBus(), ev_bus, notifier, interval=1.0)

    async def go():
        r.start()
        if r._task is not None:
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await r._task

    asyncio.run(go())
    return attempts, emitted, notifier


def test_a_slave_that_could_not_start_is_started_later(monkeypatch):
    """The regression: the broker comes up a minute after the hub did."""
    engines = []
    attempts, _, _ = _drive([_slave("ibkr-paper-1")], engines, monkeypatch,
                            fails_then_works={"ibkr-paper-1": 1})
    assert [e.slave_id for e in engines] == ["ibkr-paper-1"]
    assert attempts["ibkr-paper-1"] == 2


def test_the_late_engine_joins_the_list_the_api_reads(monkeypatch):
    """Appended to the SAME list, which is how POST /slaves already adds
    engines -- otherwise /status would never mention it and shutdown would
    never stop it."""
    engines = [_Engine("mt5-icm-1")]
    _drive([_slave("ibkr-etf-1")], engines, monkeypatch,
           fails_then_works={"ibkr-etf-1": 1})
    assert [e.slave_id for e in engines] == ["mt5-icm-1", "ibkr-etf-1"]


def test_recovery_is_announced(monkeypatch):
    _, emitted, notifier = _drive([_slave("ibkr-paper-1")], [], monkeypatch,
                                  fails_then_works={"ibkr-paper-1": 1})
    assert any(e["type"] == "slave_started_late" for e in emitted)
    assert any(k == "slave_started_late" for k, _ in notifier.sent)


def test_it_does_not_give_up(monkeypatch):
    """UNBOUNDED on purpose. A retry budget would expire overnight and
    leave the account blind until morning, which is the outcome being
    fixed rather than a safer version of it."""
    attempts, _, _ = _drive([_slave("ibkr-paper-1")], [], monkeypatch,
                            always_fails={"ibkr-paper-1"})
    assert attempts["ibkr-paper-1"] > 5, attempts


def test_it_will_not_start_a_slave_something_else_already_started(monkeypatch):
    """POST /slaves, or an operator re-adding it. A second engine on one
    broker account would have two adapters placing orders."""
    engines = [_Engine("ibkr-paper-1")]
    attempts, _, _ = _drive([_slave("ibkr-paper-1")], engines, monkeypatch,
                            fails_then_works={})
    assert attempts == {}, "started a duplicate engine for a live slave"
    assert len(engines) == 1


def test_nothing_is_armed_when_every_slave_started(monkeypatch):
    _retry(monkeypatch)
    r = engine_manager.StartupRetry([], [], SignalBus(), EventBus(),
                                    _RecordingNotifier(), interval=1.0)
    r.start()
    assert r._task is None


def test_an_interval_of_zero_disables_it(monkeypatch):
    """Restores the old behaviour for anyone who wants it."""
    _retry(monkeypatch)
    r = engine_manager.StartupRetry([_slave("x")], [], SignalBus(), EventBus(),
                                    _RecordingNotifier(), interval=0)
    r.start()
    assert r._task is None
