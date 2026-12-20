"""A retry in progress is mechanism; both ends of it are news.

`retry_async` logged every attempt at WARNING, so a slave whose terminal
was simply shut wrote three lines every forty seconds for as long as it
stayed shut. Seen on the first VPS, where mt5-icm-1 was configured
`127.0.0.1:5561` with nothing behind it on that box:

    retry 1/3 after AdapterTimeoutError: ... (sleeping 0.5s)
    retry 2/3 after AdapterTimeoutError: ... (sleeping 1.0s)
    retry 3/3 after AdapterTimeoutError: ... (sleeping 2.0s)

MT4Adapter had already been taught to say a timeout once per reason
rather than once per poll, and it made almost no difference, because
this wrapper sits upstream of it and logged three WARNINGs before the
adapter ever got to decide.

What stays loud is a RECOVERY. "It retried and then worked" is the only
outcome no caller can observe -- a failure raises, and the caller reports
that -- so a silent one would hide a broker failing half its calls.
"""
import asyncio
import logging

import pytest

from app.retry import retry_async


class _Boom(Exception):
    pass


def _run(fn, retries=3, base_delay=0.0):
    return asyncio.run(
        retry_async(fn, retries=retries, base_delay=base_delay, retryable=(_Boom,)))


def _flaky(fail_times):
    """Fails `fail_times` times, then succeeds."""
    state = {"n": 0}

    async def fn():
        state["n"] += 1
        if state["n"] <= fail_times:
            raise _Boom(f"attempt {state['n']}")
        return "ok"

    return fn, state


# ---------------- the flood ------------------------------------------

def test_the_attempts_do_not_warn(caplog):
    """The regression. Three failed attempts used to be three WARNINGs."""
    fn, _ = _flaky(99)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(_Boom):
            _run(fn)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == [], warnings


def test_the_attempts_are_still_visible_at_debug(caplog):
    """Suppressed, not discarded: the hub at DEBUG still shows each one."""
    fn, _ = _flaky(99)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(_Boom):
            _run(fn)
    debugs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert len([m for m in debugs if m.startswith("retry ")]) == 3


def test_the_failure_still_raises_for_the_caller_to_report(caplog):
    """Quieting the middle must not quiet the end. The caller logs this --
    MT4Adapter once per reason -- and cannot if it never arrives."""
    fn, _ = _flaky(99)
    with pytest.raises(_Boom, match="attempt 4"):
        _run(fn)


# ---------------- the recovery stays loud -----------------------------

def test_a_recovery_after_retrying_is_announced(caplog):
    fn, _ = _flaky(2)
    with caplog.at_level(logging.DEBUG):
        assert _run(fn) == "ok"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "succeeded on attempt 3 of 4" in warnings[0]
    assert "_Boom" in warnings[0], "the reason it had been failing is the useful part"


def test_a_call_that_never_failed_says_nothing(caplog):
    """The overwhelming majority. Logging these would be its own flood."""
    fn, _ = _flaky(0)
    with caplog.at_level(logging.DEBUG):
        assert _run(fn) == "ok"
    # Scoped to this module's logger: asyncio writes its own DEBUG line on
    # Windows ("Using proactor: IocpProactor"), which is not ours to assert
    # about and would make this fail on one platform only.
    assert [r for r in caplog.records if r.name == "app.retry"] == []


def test_one_retry_then_success_is_still_announced(caplog):
    """A broker that fails one call in two is a real problem wearing the
    appearance of a working one."""
    fn, _ = _flaky(1)
    with caplog.at_level(logging.DEBUG):
        assert _run(fn) == "ok"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "attempt 2 of 4" in warnings[0]


# ---------------- unchanged behaviour ---------------------------------

def test_a_non_retryable_error_still_propagates_at_once(caplog):
    async def fn():
        raise ValueError("a broker rejecting an order is not a retry case")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError):
            _run(fn)
    assert not [r for r in caplog.records if r.getMessage().startswith("retry ")]


def test_the_attempt_count_is_honoured():
    fn, state = _flaky(99)
    with pytest.raises(_Boom):
        _run(fn, retries=2)
    assert state["n"] == 3, "one initial call plus two retries"
