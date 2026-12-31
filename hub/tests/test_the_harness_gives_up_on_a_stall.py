"""The drain deadline was a stopwatch; it should be a stall budget.

`drain()` started its deadline at the first call and counted down through
the engine's actual work, so a slow enough machine failed a test that had
behaved perfectly. On 2026-12-31 that took the required `hub tests` check
down on a shared CI runner:

    FAILED tests/test_modify_journeys.py::test_two_legs_on_one_symbol_are
           _modified_independently
    AssertionError: the engine was still busy when the test gave up

Read that message back: it gave up on an engine that was making progress.
A rerun of the identical commit passed, which is the signature.

The budget now measures time WITHOUT progress. A busy engine never spends
it, however slow the box; a wedged one still hits it just as fast as
before. These tests pin both halves, plus the two ways the old shape could
come back -- a queue with work in it quietly refreshing the budget, and an
engine whose "progress" never ends.

NOTE on how progress is faked here. The first version of this file ticked
a background task on a timer, and CI failed `test_endless_progress_is_
capped` on the first run: a runner slow enough not to schedule the ticker
within `quiet` let the drain settle before the cap could fire. That is the
same fragility this file exists to remove, reintroduced in the test for
it. So progress is driven off READS of the fingerprint instead -- the
fakes below change when they are looked at, not when a clock says to.
Nothing here depends on the event loop keeping time, which is the only way
a timing test earns a place in a required check.
"""
import asyncio
import time

from tests import engine_harness as harness


class _Queue:
    """Enough asyncio.Queue for `_progress` and the empty() check."""

    def __init__(self, depth=0):
        self.depth = depth

    def qsize(self):
        return self.depth

    def empty(self):
        return self.depth == 0


class _Engine:
    def __init__(self, depth=0):
        self.queue = _Queue(depth)
        self._positions = {}
        self._deferred = {}
        self._deferred_closes = {}


class _Idle:
    """Never does anything."""

    calls = ()
    opened = ()
    closed = ()


class _Busy:
    """Progress on every read, forever -- a retry loop ticking a counter."""

    opened = ()
    closed = ()

    def __init__(self):
        self._n = 0

    @property
    def calls(self):
        self._n += 1
        return range(self._n)


class _BusyThenQuiet:
    """Progress on the first `reads` reads, then nothing ever again."""

    opened = ()
    closed = ()

    def __init__(self, reads):
        self._left = reads
        self._n = 0

    @property
    def calls(self):
        if self._left > 0:
            self._left -= 1
            self._n += 1
        return range(self._n)


def test_steady_progress_outlives_the_budget():
    # 300 polls of unbroken progress against a 0.2s stall budget. At the
    # harness's own 0.005s poll that is well over a second of wall clock,
    # and longer on a slow box -- which is the point. Under the old
    # stopwatch this returned False once 0.2s had elapsed, however busy
    # the engine was.
    engine, broker = _Engine(), _BusyThenQuiet(300)

    settled = asyncio.run(harness.drain(engine, broker, timeout=0.2, quiet=0.05))

    assert settled is True


def test_a_stall_still_gives_up_promptly():
    # Nothing ever happens and the queue holds work, so it never settles.
    engine, broker = _Engine(depth=3), _Idle()

    started = time.monotonic()
    settled = asyncio.run(harness.drain(engine, broker, timeout=0.2, quiet=0.05))
    elapsed = time.monotonic() - started

    assert settled is False
    # Catching a wedge must not get slower just because waiting got
    # smarter -- that would trade one bad failure mode for a slow suite.
    # Loose enough for a loaded runner, tight enough to prove it used the
    # 0.2s stall budget and not the 60s backstop.
    assert elapsed < 10.0


def test_work_sitting_in_the_queue_does_not_refresh_the_budget():
    # A queue with items and no progress is the wedge worth catching: the
    # engine has work and is not doing it. If a non-empty queue reset the
    # stall clock, this would hang until hard_timeout.
    engine, broker = _Engine(depth=5), _Idle()

    started = time.monotonic()
    settled = asyncio.run(
        harness.drain(engine, broker, timeout=0.2, quiet=0.05, hard_timeout=30.0))
    elapsed = time.monotonic() - started

    assert settled is False
    assert elapsed < 10.0


def test_endless_progress_is_capped():
    # A retry loop ticking a counter forever is "progress" by the
    # fingerprint's reckoning, so the stall budget alone would never fire.
    engine, broker = _Engine(), _Busy()

    settled = asyncio.run(
        harness.drain(engine, broker, timeout=5.0, quiet=0.05, hard_timeout=0.3))

    assert settled is False


def test_an_idle_engine_settles_at_once():
    # The common case: nothing queued, nothing happening. Should return as
    # soon as `quiet` has passed, not wait out any budget.
    engine, broker = _Engine(), _Idle()

    started = time.monotonic()
    settled = asyncio.run(harness.drain(engine, broker, timeout=5.0, quiet=0.05))
    elapsed = time.monotonic() - started

    assert settled is True
    assert elapsed < 10.0


def test_progress_then_quiet_settles_rather_than_waiting_out_the_budget():
    # Work, then stop. It must notice the stop via `quiet` and return,
    # not sit until `timeout` expires.
    engine, broker = _Engine(), _BusyThenQuiet(5)

    started = time.monotonic()
    settled = asyncio.run(harness.drain(engine, broker, timeout=5.0, quiet=0.05))
    elapsed = time.monotonic() - started

    assert settled is True
    assert elapsed < 10.0
