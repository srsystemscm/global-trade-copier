"""Contract roll: when to move, and in what order.

The ordering test is the important one. Strategies are separated by sitting
one contract month apart, so rolling the front position first would land it on
the month the next strategy still holds -- and on a netting account they merge,
which defeats the separation exactly when it matters.
"""
import datetime

import pytest

from app.contract_roll import expiry_backstop, roll_sequence, volume_crossover


# --- trigger: volume crossover --------------------------------------------

def test_does_not_roll_while_the_front_still_leads():
    """Real figures from COMEX gold: GCZ6 29,179 vs GCG7 2,098."""
    d = volume_crossover(29179, 2098)
    assert d.should_roll is False
    assert "front month still leads" in d.reason


def test_rolls_once_the_next_month_takes_over():
    d = volume_crossover(2098, 29179)
    assert d.should_roll is True
    assert "out-trading" in d.reason


def test_equal_volume_rolls_at_the_default_ratio():
    assert volume_crossover(5000, 5000).should_roll is True


def test_min_ratio_can_demand_a_clear_lead():
    assert volume_crossover(5000, 5000, min_ratio=1.5).should_roll is False
    assert volume_crossover(5000, 8000, min_ratio=1.5).should_roll is True


def test_dead_front_month_rolls_regardless():
    assert volume_crossover(0, 10).should_roll is True


@pytest.mark.parametrize("front,nxt", [(None, 100), (100, None), (None, None)])
def test_missing_volume_never_rolls(front, nxt):
    """A roll is two market orders per position. Guessing is worse than being
    a day late."""
    d = volume_crossover(front, nxt)
    assert d.should_roll is False
    assert "not rolling on a guess" in d.reason


# --- order: outermost expiry first ----------------------------------------

def _p(expiry):
    return ({"k": expiry}, {"contract_expiry": expiry})


def test_outermost_expiry_rolls_first():
    seq = roll_sequence([_p("20261229"), _p("20270428"), _p("20270224")])
    assert [p[1]["contract_expiry"] for p in seq] == ["20270428", "20270224", "20261229"]


def test_front_month_is_always_last_to_move():
    """It moves into the month the next strategy has just vacated."""
    seq = roll_sequence([_p("20270224"), _p("20261229")])
    assert seq[-1][1]["contract_expiry"] == "20261229"


def test_positions_without_an_expiry_sort_last():
    seq = roll_sequence([({}, {}), _p("20261229")])
    assert seq[0][1].get("contract_expiry") == "20261229"
    assert seq[-1][1] == {}


def test_single_position_is_unchanged():
    assert len(roll_sequence([_p("20261229")])) == 1


def test_empty_is_fine():
    assert roll_sequence([]) == []


# --- the calendar floor under the volume trigger ------------------------
#
# volume_crossover answers "don't roll" to missing figures, which is right
# for one check and the same answer forever if the data never comes. A
# position that never rolls reaches expiry and the broker settles it.


def _days_out(n):
    """An expiry n days from a fixed today, in IBKR's YYYYMMDD."""
    today = datetime.date(2026, 11, 30)
    return (today + datetime.timedelta(days=n)).strftime("%Y%m%d"), today


def test_outside_the_window_it_does_not_fire():
    expiry, today = _days_out(30)
    assert not expiry_backstop(expiry, today, 5).should_roll


def test_inside_the_window_it_rolls():
    expiry, today = _days_out(3)
    d = expiry_backstop(expiry, today, 5)
    assert d.should_roll
    assert "3 day(s) away" in d.reason


def test_the_boundary_day_rolls():
    """At or inside, not strictly inside: a limit that excludes its own
    last day is a limit nobody can rely on."""
    expiry, today = _days_out(5)
    assert expiry_backstop(expiry, today, 5).should_roll


def test_an_expiry_already_past_rolls():
    expiry, today = _days_out(-1)
    assert expiry_backstop(expiry, today, 5).should_roll


def test_no_backstop_configured_never_fires():
    """How every config written before this reads."""
    expiry, today = _days_out(0)
    for days in (None, 0):
        d = expiry_backstop(expiry, today, days)
        assert not d.should_roll
        assert "no expiry backstop" in d.reason


def test_a_missing_expiry_cannot_be_second_guessed():
    _, today = _days_out(0)
    d = expiry_backstop(None, today, 5)
    assert not d.should_roll
    assert "no contract expiry recorded" in d.reason


def test_an_unreadable_expiry_is_named_not_guessed():
    """Rolling early on a misread date pays the spread twice, and would do
    it on a schedule."""
    _, today = _days_out(0)
    d = expiry_backstop("Z6", today, 5)
    assert not d.should_roll
    assert "not a date this can read" in d.reason


def test_a_dated_expiry_with_a_time_suffix_still_parses():
    """IBKR sometimes appends one; only the date decides."""
    today = datetime.date(2026, 11, 30)
    assert expiry_backstop("20261203 14:30:00", today, 5).should_roll
