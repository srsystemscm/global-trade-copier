"""The contract roll's execution path.

Until now only the pure decision helpers were tested. The part that actually
moves money -- close the expiring contract, reopen on the next one, re-derive
the stop, carry the risk state -- had no coverage and has never run against a
live account, because it won't fire until a front month dies.
"""
import asyncio
import datetime as dt

import pytest

from app import position_store, trade_registry
from app.db import db_cursor, init_db
from tests.conftest_fakes import FakeBroker

from app.autonomous_copy_engine import AutonomousCopyEngine

SLAVE = "test-roll"


@pytest.fixture(autouse=True)
def _clean():
    init_db()
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_cursor() as cur:
        cur.execute("DELETE FROM engine_positions WHERE slave_id = ?", (SLAVE,))
        cur.execute("DELETE FROM slave_trades WHERE slave_id = ?", (SLAVE,))


def _engine(broker, **cfg):
    config = {
        "mode": "autonomous", "atr_period": 14,
        "routes": [{"symbol": "XAUUSD", "target": "GC", "month_slot": 0,
                    "sizing": {"mode": "fixed_contracts", "contracts": 1}}],
        "risk_management": {"breakeven_trigger_atr": 1.0, "trailing_atr": 1.5},
        "contract_roll": {"enabled": True, "min_volume_ratio": 1.0, "check_interval_seconds": 0},
    }
    config.update(cfg)
    return AutonomousCopyEngine(SLAVE, broker, asyncio.Queue(), config)


def _seed(engine, **over):
    pos = {
        "slave_ticket": 18, "entry_price": 4040.7, "direction": "BUY", "size": 1.0,
        "atr": 18.0, "sl": 3953.6, "tp": None, "sl_mult": 4.8, "tp_mult": None,
        "breakeven_done": False, "month_slot": 0,
        "contract_id": 462941472, "contract_local": "GCZ6", "contract_expiry": "20261229",
        "sl_order_id": 19, "tp_order_id": None,
    }
    pos.update(over)
    engine._positions[("", 379792233, "GC")] = pos
    trade_registry.record_open(SLAVE, "", 379792233, "GC", pos["slave_ticket"])
    return pos


# --- _roll_one -------------------------------------------------------------

def test_roll_closes_the_old_contract_and_opens_the_next():
    b = FakeBroker()
    e = _engine(b)
    pos = _seed(e)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "test"))

    assert b.closed == [18], "the expiring contract must be closed"
    assert len(b.opened) == 1
    assert b.opened[0]["contract_id"] == 765079322, "must open GCG7, the next liquid month"


def test_roll_preserves_direction_and_size():
    b = FakeBroker()
    e = _engine(b)
    asyncio.run(e._roll_one(("", 379792233, "GC"), _seed(e, direction="SELL", size=3.0), "t"))
    assert b.opened[0]["direction"] == "SELL"
    assert b.opened[0]["size"] == 3.0


def test_stop_is_rederived_not_transplanted():
    """The calendar spread is real money, so carrying an absolute level across
    contracts is simply wrong. The new stop comes from the stored ATR multiple
    applied to the NEW contract's own ATR and quote."""
    b = FakeBroker(quote=4120.0)
    e = _engine(b)
    pos = _seed(e, sl=3953.6, sl_mult=4.8)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))

    new_sl = b.opened[0]["sl"]
    assert new_sl != 3953.6, "stop was transplanted instead of re-derived"
    assert new_sl < 4120.0, "a long's stop must sit below the new entry"
    assert new_sl == pytest.approx(4120.0 - 4.8 * pos["atr"], rel=0.02)


def test_history_and_quote_come_from_the_new_contract():
    b = FakeBroker()
    e = _engine(b)
    asyncio.run(e._roll_one(("", 379792233, "GC"), _seed(e), "t"))
    assert ("history", "GC", 0, 765079322) in b.calls
    assert ("quote", "GC", 0, 765079322) in b.calls


def test_a_breakeven_position_still_gets_a_real_stop_distance():
    """REVERSED on 2026-11-30, and the test it replaces was deliberate:

        A position already at breakeven keeps that protection -- but
        breakeven on a different contract is the NEW entry, not the old
        price.                      ... assert b.opened[0]["sl"] == 4120.0

    The rule was carried across correctly and the situation that made it
    safe was not. On the ORIGINAL position breakeven means sl == entry ==
    4040.7 while the market has run to 4120 -- the stop sits 79 points
    below it, because the position has MOVED. After a roll the new entry
    IS the quote, so the same rule puts the stop exactly on the market the
    leg was opened at. Zero width, closed by any adverse tick, every time:
    for a BUY, quote - sl_mult * atr is always below quote, so the guard
    was always true.

    And the population it hit was the worst available. breakeven_done is
    only set once a position has run far enough in its favour to earn it,
    so this fired on precisely the long-held winners that a weekly system
    rides through several expiries -- the case rolls exist for.

    There is also nothing left to protect, which is the part the override
    missed: `close(old_ticket)` REALISES the gain. The roll is a close and
    a re-open, not a transfer, so the new leg starts at zero P&L with no
    cushion. What is deliberately not preserved is the strategy's sense of
    riding a protected winner -- that cushion is banked in cash, and
    pretending it still guards the new leg is what produced a stop that
    could not survive one tick.
    """
    b = FakeBroker(quote=4120.0)
    e = _engine(b)
    pos = _seed(e, breakeven_done=True)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))

    new_sl = b.opened[0]["sl"]
    assert new_sl != 4120.0, (
        "the stop landed exactly on the new entry -- a zero-width stop"
    )
    assert new_sl == pytest.approx(4120.0 - 4.8 * pos["atr"], rel=0.02)


def test_a_breakeven_short_is_not_given_a_zero_width_stop_either():
    b = FakeBroker(quote=4120.0)
    e = _engine(b)
    pos = _seed(e, direction="SELL", breakeven_done=True)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))
    assert b.opened[0]["sl"] == pytest.approx(4120.0 + 4.8 * pos["atr"], rel=0.02)


def test_the_breakeven_flag_is_cleared_with_the_entry_it_described():
    """Left set, the trailing monitor would work from a high-water mark
    belonging to a position that was closed and banked."""
    b = FakeBroker(quote=4120.0)
    e = _engine(b)
    pos = _seed(e, breakeven_done=True)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))
    assert pos["breakeven_done"] is False
    assert pos["entry_price"] == pytest.approx(4120.0)


def test_breakeven_and_fresh_positions_now_roll_identically():
    """Nothing is left for the flag to distinguish: both legs open at the
    same quote with the same zero P&L."""
    b1 = FakeBroker(quote=4120.0)
    e1 = _engine(b1)
    asyncio.run(e1._roll_one(("", 379792233, "GC"),
                             _seed(e1, breakeven_done=True), "t"))
    b2 = FakeBroker(quote=4120.0)
    e2 = _engine(b2)
    asyncio.run(e2._roll_one(("", 379792233, "GC"),
                             _seed(e2, breakeven_done=False), "t"))
    assert b1.opened[0]["sl"] == pytest.approx(b2.opened[0]["sl"])


def test_a_target_is_re_derived_like_the_stop():
    b = FakeBroker(quote=4120.0)
    e = _engine(b)
    pos = _seed(e, tp_mult=2.0, tp=4200.0)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))
    assert b.opened[0]["tp"] == pytest.approx(4120.0 + 2.0 * pos["atr"], rel=0.02)


def test_registry_and_stored_state_follow_the_roll():
    b = FakeBroker()
    e = _engine(b)
    pos = _seed(e)
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))

    assert pos["contract_local"] == "GCG7"
    assert pos["slave_ticket"] == b.opened[0]["ticket"]
    (_, stored), = position_store.load_all(SLAVE)
    assert stored["contract_local"] == "GCG7"
    assert stored["slave_ticket"] == b.opened[0]["ticket"]

    mappings = trade_registry.get_open_mappings(SLAVE, "", 379792233)
    assert mappings[0].slave_ticket == b.opened[0]["ticket"]


def test_roll_stops_at_the_end_of_the_chain():
    b = FakeBroker()
    e = _engine(b)
    pos = _seed(e, contract_id=776689881, contract_local="GCJ7")  # last in chain
    asyncio.run(e._roll_one(("", 379792233, "GC"), pos, "t"))
    assert b.closed == [], "must not close a position it can't reopen"
    assert b.opened == []


# --- _check_rolls ----------------------------------------------------------

def test_no_roll_while_the_front_month_still_leads():
    b = FakeBroker(volumes={0: 30000.0, 1: 2000.0})
    e = _engine(b)
    _seed(e)
    asyncio.run(e._check_rolls())
    assert b.opened == []


def test_rolls_once_the_next_month_takes_over():
    b = FakeBroker(volumes={0: 2000.0, 1: 30000.0})
    e = _engine(b)
    _seed(e)
    asyncio.run(e._check_rolls())
    assert len(b.opened) == 1


def test_disabled_means_never():
    b = FakeBroker(volumes={0: 1.0, 1: 99999.0})
    e = _engine(b, contract_roll={"enabled": False})
    _seed(e)
    asyncio.run(e._check_rolls())
    assert b.opened == []


def test_outermost_contract_rolls_first():
    """Front-first would move a position into the month the next strategy
    still holds, and on a netting account they would merge."""
    b = FakeBroker(volumes={0: 2000.0, 1: 30000.0})
    e = _engine(b)
    e._positions[("", 111, "GC")] = {**_seed(e), "slave_ticket": 18,
                                 "contract_id": 462941472, "contract_local": "GCZ6",
                                 "contract_expiry": "20261229"}
    e._positions[("", 222, "GC")] = {**_seed(e), "slave_ticket": 28,
                                 "contract_id": 765079322, "contract_local": "GCG7",
                                 "contract_expiry": "20270224"}
    e._positions.pop(("", 379792233, "GC"), None)
    asyncio.run(e._check_rolls())
    assert b.closed[0] == 28, "the outer position (GCG7) must vacate first"


def test_a_failed_leg_halts_that_symbol_sweep():
    """Continuing would move the next position into a contract the previous
    one failed to vacate."""
    b = FakeBroker(volumes={0: 2000.0, 1: 30000.0})
    b.fail_open_on = 0
    e = _engine(b)
    e._positions[("", 111, "GC")] = {**_seed(e), "slave_ticket": 18,
                                 "contract_id": 462941472, "contract_local": "GCZ6",
                                 "contract_expiry": "20261229"}
    e._positions[("", 222, "GC")] = {**_seed(e), "slave_ticket": 28,
                                 "contract_id": 765079322, "contract_local": "GCG7",
                                 "contract_expiry": "20270224"}
    e._positions.pop(("", 379792233, "GC"), None)
    asyncio.run(e._check_rolls())
    assert len(b.opened) == 0
    assert len(b.closed) == 1, "swept on after a failure instead of halting"


def test_positions_without_a_contract_are_skipped():
    """MT4 and equity legs have no contract months."""
    b = FakeBroker(volumes={0: 2000.0, 1: 30000.0})
    e = _engine(b)
    _seed(e, contract_id=None)
    asyncio.run(e._check_rolls())
    assert b.opened == []


# --- the calendar backstop, in the sweep -----------------------------------
#
# The volume trigger declining is not the same as nothing being wrong. If
# the figures stop arriving -- or the adapter never had any -- the front
# month still expires on its published date, and the broker settles what
# is left on it.


def _expiry_in(days):
    return (dt.datetime.now(dt.timezone.utc).date()
            + dt.timedelta(days=days)).strftime("%Y%m%d")


def _roll_cfg(**over):
    cfg = {"enabled": True, "min_volume_ratio": 1.0, "check_interval_seconds": 0}
    cfg.update(over)
    return {"contract_roll": cfg}


def test_the_backstop_rolls_what_volume_would_not():
    """Front still out-trading the next -- and three days from expiry."""
    b = FakeBroker(volumes={0: 30000.0, 1: 2000.0})
    e = _engine(b, **_roll_cfg(days_before_expiry=5))
    _seed(e, contract_expiry=_expiry_in(3))
    asyncio.run(e._check_rolls())
    assert len(b.opened) == 1, "the front month was left to expire"


def test_volume_still_decides_outside_the_window():
    b = FakeBroker(volumes={0: 30000.0, 1: 2000.0})
    e = _engine(b, **_roll_cfg(days_before_expiry=5))
    _seed(e, contract_expiry=_expiry_in(40))
    asyncio.run(e._check_rolls())
    assert b.opened == [], "rolled on the calendar with liquidity still in the front"


def test_an_adapter_with_no_volume_can_still_roll():
    """THE HOLE THIS CLOSES. NotImplementedError used to `continue`, so a
    broker that cannot report volume could never roll any position at
    all -- and that is the case most in need of a calendar."""

    class _NoVolume(FakeBroker):
        async def get_contract_volume(self, symbol, month_slot=0, contract_id=None):
            raise NotImplementedError

    b = _NoVolume()
    e = _engine(b, **_roll_cfg(days_before_expiry=5))
    _seed(e, contract_expiry=_expiry_in(2))
    asyncio.run(e._check_rolls())
    assert len(b.opened) == 1


def test_no_volume_and_no_backstop_still_rolls_nothing():
    """The guard against over-correcting: without a configured limit there
    is no rule to apply, and rolling on a guess is what the trigger
    refuses to do in the first place."""

    class _NoVolume(FakeBroker):
        async def get_contract_volume(self, symbol, month_slot=0, contract_id=None):
            raise NotImplementedError

    b = _NoVolume()
    e = _engine(b, **_roll_cfg())
    _seed(e, contract_expiry=_expiry_in(1))
    asyncio.run(e._check_rolls())
    assert b.opened == []


def test_the_nearest_expiry_decides_for_the_whole_symbol():
    """The sweep moves the ladder together, so the contract with delivery
    on it is the one that sets the deadline -- not the outermost."""
    b = FakeBroker(volumes={0: 30000.0, 1: 2000.0})
    e = _engine(b, **_roll_cfg(days_before_expiry=5))
    _seed(e, contract_expiry=_expiry_in(2))
    e._positions[("", 379792234, "GC")] = {
        "slave_ticket": 19, "entry_price": 4040.7, "direction": "BUY", "size": 1.0,
        "atr": 18.0, "sl": 3953.6, "tp": None, "sl_mult": 4.8, "tp_mult": None,
        "breakeven_done": False, "month_slot": 1,
        "contract_id": 765079322, "contract_local": "GCG7",
        "contract_expiry": _expiry_in(90), "sl_order_id": None, "tp_order_id": None,
    }
    trade_registry.record_open(SLAVE, "", 379792234, "GC", 19)
    asyncio.run(e._check_rolls())
    assert len(b.opened) == 2, "the far leg's expiry held the near one in place"


def test_a_missing_expiry_does_not_fire_the_backstop():
    b = FakeBroker(volumes={0: 30000.0, 1: 2000.0})
    e = _engine(b, **_roll_cfg(days_before_expiry=5))
    _seed(e, contract_expiry=None)
    asyncio.run(e._check_rolls())
    assert b.opened == []
