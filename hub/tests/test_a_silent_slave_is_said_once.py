"""A terminal that is closed should not write an ERROR a minute forever.

mt5-dwx-futures-1 logged

    MT4Adapter[mt5-dwx-futures-1] timed out waiting for ACK on POSITIONS

every 60 seconds for days, while its slave was PAUSED and its terminal
deliberately shut. Nothing was wrong: whatever polls kept asking and the
adapter kept answering honestly that nobody replied.

An ERROR a minute for a state somebody chose is how a log stops being
read, and on an unattended box the log is the only thing that would
carry a real failure. Same rule the startup retry settled on (codex
L-42): say it once per reason, and say the recovery.

Keyed by COMMAND, because PING going quiet while OPEN still works is a
different fact from both going quiet.
"""
import asyncio
import logging

import pytest

from app.adapters.base import AdapterTimeoutError
from app.adapters.mt4 import MT4Adapter


class _DeafSocket:
    """Accepts sends, never replies."""

    def __init__(self):
        self.sent = []

    async def send_string(self, payload):
        self.sent.append(payload)

    async def recv(self):
        await asyncio.sleep(10)  # longer than the adapter's timeout
        return "{}"

    def close(self, linger=0):
        pass


class _AnsweringSocket(_DeafSocket):
    """BYTES, and a status the adapter accepts.

    zmq's recv returns bytes and _request_once calls .decode on it, so a
    fake replying with str passes nothing through the real code path --
    the mistake codex L-35 is about.
    """

    def __init__(self, reply=b'{"status":"ok"}'):
        super().__init__()
        self.reply = reply

    async def recv(self):
        return self.reply


def _adapter(sock):
    a = MT4Adapter.__new__(MT4Adapter)
    a.slave_id = "mt5-dwx-futures-1"
    a.timeout_s = 0.05
    a.sock = sock
    a._silent = {}
    a._lock = asyncio.Lock()
    a._open_socket = lambda: None
    # retries off: this file is about what gets LOGGED per attempt, and
    # the retry ladder would multiply every count under test.
    a.max_retries = 0
    a.retry_base_delay = 0.0
    return a


def _ask(adapter, cmd="POSITIONS"):
    with pytest.raises(AdapterTimeoutError):
        asyncio.run(adapter._request({"cmd": cmd}, retries=0))


# ---------------- said once -------------------------------------------

def test_the_first_silence_is_an_error(caplog):
    a = _adapter(_DeafSocket())
    with caplog.at_level(logging.DEBUG):
        _ask(a)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "POSITIONS" in errors[0].getMessage()


def test_the_repeats_are_not(caplog):
    """Six polls, one ERROR. This is the whole point."""
    a = _adapter(_DeafSocket())
    with caplog.at_level(logging.DEBUG):
        for _ in range(6):
            _ask(a)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]


def test_a_repeat_still_says_something_at_debug(caplog):
    """Suppressed, not discarded: -v on the hub still shows every poll."""
    a = _adapter(_DeafSocket())
    with caplog.at_level(logging.DEBUG):
        _ask(a)
        _ask(a)
    debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("still silent" in r.getMessage() for r in debugs)


def test_each_command_gets_its_own_say(caplog):
    """PING going quiet while OPEN still works is a different fact."""
    a = _adapter(_DeafSocket())
    with caplog.at_level(logging.DEBUG):
        _ask(a, "POSITIONS")
        _ask(a, "PING")
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert any("POSITIONS" in m for m in errors)
    assert any("PING" in m for m in errors)


# ---------------- and the recovery is loud ----------------------------

def test_coming_back_is_announced(caplog):
    """Suppressing repeats is only safe if the recovery is loud -- otherwise
    a slave that went quiet for an hour leaves one ERROR and no ending."""
    a = _adapter(_DeafSocket())
    _ask(a)
    a.sock = _AnsweringSocket()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(a._request({"cmd": "POSITIONS"}, retries=0))
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("answering again" in m for m in warnings), warnings


def test_a_slave_that_never_went_quiet_says_nothing(caplog):
    a = _adapter(_AnsweringSocket())
    with caplog.at_level(logging.DEBUG):
        asyncio.run(a._request({"cmd": "POSITIONS"}, retries=0))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_going_quiet_again_is_an_error_again(caplog):
    """The suppression resets with the recovery, or the second outage is
    the one nobody hears about."""
    a = _adapter(_DeafSocket())
    _ask(a)
    a.sock = _AnsweringSocket()
    asyncio.run(a._request({"cmd": "POSITIONS"}, retries=0))
    a.sock = _DeafSocket()
    # Cleared: caplog collects for the whole test, so the first outage's
    # ERROR is still in there and would be counted as this one.
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        _ask(a)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
