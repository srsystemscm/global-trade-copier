"""When to roll a futures position, and in what order.

Positions held across an expiry have to move to the next contract. Two things
make this more than a loop:

1. **Trigger.** Calendar rules ("N days before expiry") don't match where the
   liquidity actually is. The market's own answer is the volume crossover:
   once the next month out-trades the front, the front is dying. Measured on
   COMEX gold, the front carried 29,179 contracts/day against the next at
   2,098 -- nowhere near a crossover, so nothing rolls yet.

2. **Order.** Strategies are separated by sitting one contract month apart.
   Roll the front position first and it lands on the month the next strategy
   is still holding, and on a netting account they merge -- the separation
   fails exactly when it's under stress. So a roll is a coordinated sweep per
   symbol, **outermost expiry first**, which always moves into empty space.

3. **A floor under both.** The volume trigger refuses to act on missing
   data -- right for one check, and no answer at all if the data stays
   missing, because the position then rides into expiry and takes
   delivery. `expiry_backstop` is the limit: past it the contract rolls
   on the calendar whatever volume says, or cannot be read.

The decision functions are pure so they can be tested without a broker.
"""
import datetime as dt
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple


@dataclass
class RollDecision:
    should_roll: bool
    reason: str


def volume_crossover(
    front_volume: Optional[float],
    next_volume: Optional[float],
    min_ratio: float = 1.0,
) -> RollDecision:
    """Roll when the next month's volume reaches `min_ratio` x the front's.

    Missing volume means "don't roll": rolling is two market orders per
    position, and doing that on a guess is worse than being a day late.
    """
    if front_volume is None or next_volume is None:
        return RollDecision(False, "no volume figures available, not rolling on a guess")
    if front_volume <= 0:
        return RollDecision(True, f"front month has no volume ({front_volume}), it's done")
    ratio = next_volume / front_volume
    if ratio >= min_ratio:
        return RollDecision(
            True,
            f"next month out-trading front: {next_volume:.0f} vs {front_volume:.0f} "
            f"(ratio {ratio:.2f} >= {min_ratio})",
        )
    return RollDecision(
        False,
        f"front month still leads: {front_volume:.0f} vs {next_volume:.0f} (ratio {ratio:.2f})",
    )


def expiry_backstop(
    expiry: Optional[str],
    today: dt.date,
    days_before: Optional[int],
) -> RollDecision:
    """Roll on the calendar once `expiry` is within `days_before` days.

    THE TRIGGER IS NOT A FLOOR. volume_crossover answers "don't roll" to
    missing volume figures, which is correct for any single check -- two
    market orders per position on a guess is worse than being a day late
    -- but it is the same answer every time the data is absent, and an
    adapter with no volume at all gets it forever. The position then
    reaches expiry and the broker settles it: delivery, or a forced
    liquidation at whatever the close happens to be.

    So this is deliberately the dumbest rule available. It does not look
    at liquidity, it cannot be argued with, and it exists for the days
    when nothing else fires.

    `days_before` of None or 0 means no backstop, which is how every
    config that predates it reads.
    """
    if not days_before:
        return RollDecision(False, "no expiry backstop configured")
    if not expiry:
        return RollDecision(
            False, "no contract expiry recorded, so the backstop cannot be applied")
    try:
        # IBKR writes YYYYMMDD. Anything else is NAMED rather than guessed
        # at: rolling early on a misread date costs the spread twice, and
        # a wrong guess here would do it on a schedule.
        day = dt.datetime.strptime(str(expiry)[:8], "%Y%m%d").date()
    except ValueError:
        return RollDecision(
            False, f"contract expiry {expiry!r} is not a date this can read")

    left = (day - today).days
    if left <= int(days_before):
        return RollDecision(
            True,
            f"expiry backstop: {day.isoformat()} is {left} day(s) away, "
            f"at or inside the {int(days_before)}-day limit",
        )
    return RollDecision(
        False,
        f"expiry {day.isoformat()} is {left} day(s) away, outside the "
        f"{int(days_before)}-day backstop",
    )


def roll_sequence(positions: Sequence[Tuple[Any, dict]]) -> List[Tuple[Any, dict]]:
    """Positions ordered outermost expiry first.

    This ordering is the whole safety property. Front-first would move a
    position into the contract the next strategy still occupies; outermost
    -first always vacates into empty space ahead of it.

    Positions with no recorded expiry sort last -- they can't be placed in the
    sequence safely, so they move once everything known has cleared.
    """
    return sorted(
        positions,
        key=lambda kv: (kv[1].get("contract_expiry") or ""),
        reverse=True,
    )
