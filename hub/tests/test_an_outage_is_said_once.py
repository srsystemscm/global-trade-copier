"""An outage that is still an outage is not news every minute.

On 2026-12-20 IB Gateway went down around the weekly IBKR reset and
nothing restarted it, because the IBC scheduled task is triggered at boot.
The hub did exactly what it was built to do -- retry forever -- and wrote
this, per slave, per minute, for a day and a half:

    WARNING app.watchdog: slave=ibkr-paper-1 session recovery attempt 1981
            failed: could not connect to IBKR TWS/Gateway at 127.0.0.1:4002
    ERROR   ib_async.client: API connection failed: ConnectionRefusedError
    ERROR   ib_async.client: Make sure API port on TWS/IBG is open
    INFO    ib_async.client: Connecting to 127.0.0.1:4002 with clientId 1...
    INFO    ib_async.client: Disconnecting

Attempt 1981 says nothing attempt 2 did not. `hub.log` rotates at 5 MB, so
the flood does not fill the disk; what it does is evict the history needed
to diagnose the outage, which is worse than filling it.

Two halves, because they fail for different reasons. Our own code knows it
is inside a retry loop and can say the reason once and mean it. A library
cannot know that, so its repetition is collapsed at the handler instead.

What stays loud either way: a CHANGE of reason, and the recovery.
"""
import asyncio
import logging

from app.events import EventBus
from app.logging_config import CollapseRepeatsFilter
from app.notifier import Notifier
from app.watchdog import SlaveWatchdog


class _Adapter:
    async def get_status(self):
        return True

    async def get_account_summary(self, account_type):
        raise NotImplementedError


def _watchdog(recover):
    return SlaveWatchdog(
        "s1", _Adapter(), EventBus(), Notifier(),
        account_types=[None], poll_interval=0.01, drawdown_alert_pct=0.05,
        recover=recover,
        recovery_max_attempts=99,   # not the subject here; don't escalate
        recovery_base_delay=0.0,
        recovery_max_delay=0.0,
    )


def _failing(reasons):
    """Raises each reason in turn, then succeeds.

    A reason of None means "succeed here", which ends the recovery loop.
    """
    state = {"n": 0}

    async def recover():
        i = state["n"]
        state["n"] += 1
        if i < len(reasons) and reasons[i] is not None:
            raise RuntimeError(reasons[i])
        return None

    return recover


def _recovery_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "session recovery failed" in r.getMessage()]


def _recovery_debugs(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.DEBUG and "session recovery attempt" in r.getMessage()]


# --- the watchdog's own line ------------------------------------------


def test_one_reason_repeating_warns_once(caplog):
    caplog.set_level(logging.DEBUG)
    same = ["gateway refused the connection"] * 6
    asyncio.run(_watchdog(_failing(same))._recover_session())

    assert len(_recovery_warnings(caplog)) == 1


def test_the_repeats_are_still_visible_at_debug(caplog):
    caplog.set_level(logging.DEBUG)
    same = ["gateway refused the connection"] * 6
    asyncio.run(_watchdog(_failing(same))._recover_session())

    # Five repeats after the one that warned -- nothing is thrown away,
    # it is just not shouted.
    assert len(_recovery_debugs(caplog)) == 5


def test_the_attempt_number_survives_in_the_debug_line(caplog):
    caplog.set_level(logging.DEBUG)
    asyncio.run(_watchdog(_failing(["same"] * 4))._recover_session())

    # The count is what tells you an outage is long rather than new, so it
    # must still be recoverable from the log.
    assert any("attempt 4" in r.getMessage() for r in _recovery_debugs(caplog))


def test_a_change_of_reason_is_news(caplog):
    caplog.set_level(logging.DEBUG)
    reasons = ["connection refused", "connection refused",
               "gateway says not logged in", "gateway says not logged in"]
    asyncio.run(_watchdog(_failing(reasons))._recover_session())

    warned = [r.getMessage() for r in _recovery_warnings(caplog)]
    assert len(warned) == 2
    assert "connection refused" in warned[0]
    assert "not logged in" in warned[1]


def test_a_reason_that_comes_back_is_said_again(caplog):
    caplog.set_level(logging.DEBUG)
    # A flapping Gateway: refused, then a different fault, then refused.
    reasons = ["refused", "half open", "refused"]
    asyncio.run(_watchdog(_failing(reasons))._recover_session())

    assert len(_recovery_warnings(caplog)) == 3


def test_the_recovery_is_still_announced(caplog):
    caplog.set_level(logging.DEBUG)
    asyncio.run(_watchdog(_failing(["down", "down"]))._recover_session())

    # "It retried and then worked" is the outcome no caller can observe.
    assert any("recovered" in r.getMessage().lower() for r in caplog.records)


def test_a_session_that_recovers_first_time_says_nothing_alarming(caplog):
    caplog.set_level(logging.DEBUG)
    asyncio.run(_watchdog(_failing([None]))._recover_session())

    assert _recovery_warnings(caplog) == []


def test_an_error_with_no_message_still_names_itself(caplog):
    caplog.set_level(logging.DEBUG)

    class _Mute(Exception):
        pass

    state = {"n": 0}

    async def recover():
        state["n"] += 1
        if state["n"] <= 2:
            raise _Mute()   # str(exc) is ""
        return None

    asyncio.run(_watchdog(recover)._recover_session())

    warned = _recovery_warnings(caplog)
    assert len(warned) == 1
    # Blank would make the line useless, which is how a silent failure
    # mode gets mistaken for a quiet one.
    assert "_Mute" in warned[0].getMessage()


# --- the library's lines ----------------------------------------------


def _record(name, msg, created):
    r = logging.LogRecord(name, logging.ERROR, __file__, 1, msg, None, None)
    r.created = created
    return r


def test_a_library_repeat_is_dropped():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    first = _record("ib_async.client", "API connection failed", 1000.0)
    again = _record("ib_async.client", "API connection failed", 1060.0)

    assert f.filter(first) is True
    assert f.filter(again) is False


def test_it_speaks_up_again_once_the_window_passes():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    assert f.filter(_record("ib_async.client", "API connection failed", 1000.0)) is True
    assert f.filter(_record("ib_async.client", "API connection failed", 1599.0)) is False
    # An ONGOING outage still has to be visible, or a silent log becomes
    # indistinguishable from a fixed problem.
    assert f.filter(_record("ib_async.client", "API connection failed", 1601.0)) is True


def test_a_different_message_is_never_suppressed():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    assert f.filter(_record("ib_async.client", "API connection failed", 1000.0)) is True
    assert f.filter(_record("ib_async.client", "Peer closed connection", 1001.0)) is True


def test_a_different_port_is_a_different_message():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    a = "Connect call failed ('127.0.0.1', 4002)"
    b = "Connect call failed ('127.0.0.1', 4001)"
    assert f.filter(_record("ib_async.client", a, 1000.0)) is True
    assert f.filter(_record("ib_async.client", b, 1001.0)) is True


def test_our_own_logs_are_left_alone():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    # app.* handles its own repetition and says something meaningful on a
    # change. Collapsing it here would hide that.
    for t in (1000.0, 1001.0, 1002.0):
        assert f.filter(_record("app.watchdog", "slave=s1 is down", t)) is True


def test_a_child_logger_is_covered():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    assert f.filter(_record("ib_async.wrapper", "same thing", 1000.0)) is True
    assert f.filter(_record("ib_async.wrapper", "same thing", 1001.0)) is False


def test_a_lookalike_logger_name_is_not_covered():
    f = CollapseRepeatsFilter(("ib_async",), every=600.0)
    # "ib_asyncx" is not a child of "ib_async".
    assert f.filter(_record("ib_asyncx", "same thing", 1000.0)) is True
    assert f.filter(_record("ib_asyncx", "same thing", 1001.0)) is True


def test_the_memory_does_not_grow_without_bound():
    f = CollapseRepeatsFilter(("ib_async",), every=10.0)
    for i in range(400):
        f.filter(_record("ib_async.client", f"message {i}", 1000.0 + i))

    assert len(f._seen) <= 256
