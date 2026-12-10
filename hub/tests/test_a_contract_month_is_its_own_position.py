"""March gold and June gold are two positions, not one.

The netting guard matched on the bare symbol:

    existing = [... if key[2] == symbol and key[0] == signal.account]

so every leg on MGC counted against every other, whatever month it was in.
A route listing month_slot 0 and month_slot 1 as successive candidates
could therefore never reach the second: the slot-0 leg was counted again
while slot 1 was evaluated, the identical refusal came back, and the engine
reported the whole list exhausted -- "nothing tradeable among MGC". The
month tier was modelled in Route, configurable, recorded on every position
and persisted by position_store, and it did nothing at all.

It matters because a futures account NETS. Two strategies long the same
contract become one broker position with one average and room for one
stop, and the legs stop being true to the magic that opened them. A second
contract month is the account's own answer to that: a genuinely separate
position, its own stop, closed without touching the first.

The scopes are split rather than simply swapped, because the three checks
are not asking the same question:

    opposing / max_legs      per CONTRACT -- what the broker will hold
    max_aggregate_risk_pct   per SYMBOL   -- two gold months are one bet

Keying the risk budget on the contract would have turned a cap into a
per-month allowance, which is how a limit gets subverted while appearing
to be honoured.
"""
import asyncio

from app.autonomous_copy_engine import AutonomousCopyEngine
from app.models import Signal
from tests import engine_harness as harness
from tests.conftest_fakes import FakeBroker

ACCT = "ICM-44964870"


class _Broker(FakeBroker):
    def __init__(self):
        super().__init__(balance=250_000.0, quote=100.0)

    async def get_price_history(self, symbol, period, month_slot=0,
                                contract_id=None, bar_size=None):
        from app.adapters.base import Bar
        return [Bar(high=101.0, low=99.0, close=100.0) for _ in range(40)]

    async def get_quote(self, symbol, month_slot=0, contract_id=None):
        return 100.0


def _cfg(slots=(0, 1), netting=None):
    """One symbol, one target, successive CONTRACT MONTHS as the candidates.

    Deliberately not two different tickers: that case already worked, and
    it is what disguised this one.
    """
    cfg = {
        "mode": "autonomous",
        "atr_period": 14,
        "sizing": {"mode": "pct_risk", "risk_pct": 0.02,
                   "capital_base": "balance", "rounding": "floor"},
        "routes": [{"symbol": "XAUUSD", "target": "MGC", "month_slot": s}
                   for s in slots],
    }
    if netting is not None:
        cfg["netting"] = netting
    return cfg


def _deep_cfg(netting=None):
    """Front, next, the one after, and an ETF behind all three.

    A WEEKLY system can hold a contract further out than a daily one wants
    to touch, so the chain has to be as long as the config cares to make it
    rather than a pair. The ETF goes last because the futures leg is the
    one being mirrored; it is there for when the months run out.
    """
    cfg = {
        "mode": "autonomous",
        "atr_period": 14,
        "sizing": {"mode": "pct_risk", "risk_pct": 0.02,
                   "capital_base": "balance", "rounding": "floor"},
        "routes": [
            {"symbol": "XAUUSD", "target": "MGC", "month_slot": 0},
            {"symbol": "XAUUSD", "target": "MGC", "month_slot": 1},
            {"symbol": "XAUUSD", "target": "MGC", "month_slot": 2},
            {"symbol": "XAUUSD", "target": "UGL", "month_slot": 0},
        ],
    }
    if netting is not None:
        cfg["netting"] = netting
    return cfg


def _sig(ticket, direction="BUY", magic=1001):
    stop = 90.0 if direction == "BUY" else 110.0
    return Signal(ticket=ticket, symbol="XAUUSD", action="OPEN",
                  direction=direction, lots=1.0, price=100.0, sl=stop,
                  account=ACCT, atr=2.0, magic=magic)


async def _noop():
    return None


def _run(cfg, signals):
    broker = _Broker()
    queue: asyncio.Queue = asyncio.Queue()
    engine = AutonomousCopyEngine("s", broker, queue, cfg)
    events = []
    engine._emit = lambda name, **kw: events.append((name, kw)) or _noop()

    async def go():
        engine.start()
        try:
            settled = await harness.feed(engine, signals, broker)
            assert settled, "the engine was still busy when the test gave up"
        finally:
            await engine.stop()

    asyncio.run(go())
    return broker, engine, events


def _slots(broker):
    return [o["month_slot"] for o in broker.opened]


# ---------------- the defect ------------------------------------------

def test_a_second_strategy_goes_to_the_next_month():
    """The regression. Two magics, both long, one leg allowed per contract:
    the second belongs on the next month, not nowhere."""
    broker, _, _ = _run(_cfg(netting={"max_legs": 1}),
                        [_sig(1, magic=1001), _sig(2, magic=1002)])
    assert _slots(broker) == [0, 1], (
        "the slot-0 leg was counted again while slot 1 was evaluated, so the "
        "candidate list was reported exhausted with a month still free"
    )


def test_opposing_sides_may_be_held_in_different_months():
    """A netting account can be long March and short June -- they are
    different contracts. Refusing it denies capacity the account has."""
    broker, _, _ = _run(_cfg(netting={"max_legs": 1, "allow_opposing": False}),
                        [_sig(11, "BUY"), _sig(12, "SELL")])
    assert _slots(broker) == [0, 1]
    assert [o["direction"] for o in broker.opened] == ["BUY", "SELL"]


# ---------------- what must NOT have changed ---------------------------

def test_the_same_month_still_nets():
    """The guard still does its job within one contract: a second long on
    the SAME month has nowhere to go once the limit is reached."""
    broker, _, _ = _run(_cfg(slots=(0,), netting={"max_legs": 1}),
                        [_sig(1), _sig(2)])
    assert _slots(broker) == [0], "a second leg stacked onto one contract"


def test_opposing_into_the_same_month_is_still_a_wall():
    broker, _, _ = _run(_cfg(slots=(0,), netting={"allow_opposing": False}),
                        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [o["direction"] for o in broker.opened] == ["BUY"]


def test_the_months_are_tried_in_the_order_configured():
    """A fallback, not a round robin. The front month is listed first
    because it is the liquid one."""
    broker, _, _ = _run(_cfg(netting={"max_legs": 2}),
                        [_sig(1), _sig(2)])
    assert _slots(broker) == [0, 0], "spread across months with room on the front"


def test_an_exhausted_month_list_is_still_refused():
    broker, _, events = _run(_cfg(netting={"max_legs": 1}),
                             [_sig(1), _sig(2), _sig(3)])
    assert _slots(broker) == [0, 1]
    assert any(n == "netting_refused" for n, _ in events)


def test_the_refusal_names_the_month_it_is_about():
    """"already holding 1 BUY leg(s) on MGC" was true of a different
    contract, which is how this stayed invisible."""
    _, _, events = _run(_cfg(slots=(0,), netting={"max_legs": 1}),
                        [_sig(1), _sig(2)])
    said = " ".join(str(kw) for n, kw in events if n == "netting_refused")
    assert "month_slot 0" in said, said


# ---------------- the chain that CANNOT be expressed yet ---------------
#
# "front + next + next + ETF" is the shape a weekly system wants, and the
# config has no way to say it. The two list forms each miss half:
#
#     "target":  ["MGC", "UGL"]        a real fallback chain -- but every
#                                      candidate shares the ENTRY's single
#                                      month_slot, so the months are out
#     separate entries, one per slot   not a chain at all. _handle_open
#                                      runs `for route in routes:` and
#                                      opens EACH, which is fan-out; the
#                                      repeat guard then suppresses the
#                                      same-symbol ones as duplicate opens
#
# The netting fix above is necessary for the chain and not sufficient for
# it. These tests hold the present behaviour still so the gap is recorded
# where it will be read, rather than rediscovered.


def test_separate_entries_fan_out_rather_than_falling_back():
    """Two targets, two positions -- for the SAME signal. Whatever else
    this is, it is not "the ETF when the futures are full"."""
    broker, _, _ = _run(
        {"mode": "autonomous", "atr_period": 14,
         "sizing": {"mode": "pct_risk", "risk_pct": 0.02,
                    "capital_base": "balance", "rounding": "floor"},
         "routes": [{"symbol": "XAUUSD", "target": "MGC", "month_slot": 0},
                    {"symbol": "XAUUSD", "target": "UGL", "month_slot": 0}]},
        [_sig(1)])
    assert [o["symbol"] for o in broker.opened] == ["MGC", "UGL"], (
        "one signal opened two positions: separate route entries are a "
        "fan-out, so an ETF listed this way is a second leg, not a reserve"
    )


def test_a_second_month_entry_is_swallowed_as_a_duplicate():
    """Why the months cannot simply be listed. The guard keys on the
    TARGET SYMBOL, so MGC slot 1 looks like MGC slot 0 arriving twice."""
    broker, _, events = _run(_cfg(slots=(0, 1)), [_sig(1)])
    assert [o["month_slot"] for o in broker.opened] == [0]
    assert any(n == "duplicate_open_ignored" for n, _ in events), (
        "the second month was dropped silently rather than as a duplicate"
    )


def test_a_target_list_without_slots_still_shares_one():
    """Back compatibility. Every route written before month_slots existed
    means what it always meant: the entry's slot, for all of them."""
    from app.routing import resolve_routes
    cfg = {"routes": [{"symbol": "XAUUSD", "target": ["MGC", "UGL"],
                       "month_slot": 1}]}
    route, = resolve_routes(cfg, _sig(1))
    assert route.candidate_slots() == [("MGC", 1), ("UGL", 1)]


# ---------------- the chain, once it can name its months ---------------
#
#     "target":      ["MGC", "MGC", "MGC", "UGL"]
#     "month_slots": [0,     1,     2,     0    ]
#
# One entry, so it is a FALLBACK and not a fan-out, and the slots are
# positional so each candidate names its own contract. The ETF sits last
# because the months are the real exposure and it is what you reach for
# when they run out.


def _chain_cfg(netting=None, targets=("MGC", "MGC", "MGC", "UGL"),
               slots=(0, 1, 2, 0)):
    cfg = {
        "mode": "autonomous",
        "atr_period": 14,
        "sizing": {"mode": "pct_risk", "risk_pct": 0.02,
                   "capital_base": "balance", "rounding": "floor"},
        "routes": [{"symbol": "XAUUSD", "target": list(targets),
                    "month_slots": list(slots)}],
    }
    if netting is not None:
        cfg["netting"] = netting
    return cfg


def test_four_strategies_take_three_months_and_then_the_etf():
    """The shape this was all for. Four magics, four separate positions,
    none of them netted onto another."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 1}),
                        [_sig(i, magic=1000 + i) for i in range(1, 5)])
    assert [(o["symbol"], o["month_slot"]) for o in broker.opened] == [
        ("MGC", 0), ("MGC", 1), ("MGC", 2), ("UGL", 0),
    ]


def test_the_etf_is_a_last_resort_not_a_peer():
    """Two magics with three months free never reach it."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 1}),
                        [_sig(1, magic=1001), _sig(2, magic=1002)])
    assert [o["symbol"] for o in broker.opened] == ["MGC", "MGC"]


def test_each_month_keeps_its_own_leg_limit():
    """max_legs is per contract the whole way down: two each across three
    months is six positions, not two."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 2}),
                        [_sig(i, magic=1000 + i) for i in range(1, 7)])
    assert [o["month_slot"] for o in broker.opened] == [0, 0, 1, 1, 2, 2]


def test_an_opposing_leg_walks_to_the_next_month_too():
    """A short need not wait for a long to close: the next month holds it
    as its own position."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 1, "allow_opposing": False}),
                        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [(o["month_slot"], o["direction"]) for o in broker.opened] == [
        (0, "BUY"), (1, "SELL"),
    ]


def test_a_short_slot_list_is_refused_rather_than_padded():
    """A list one short is a typo. Padding it would put a leg on a
    contract nobody chose."""
    import pytest

    from app.routing import resolve_routes
    cfg = {"routes": [{"symbol": "XAUUSD", "target": ["MGC", "MGC", "UGL"],
                       "month_slots": [0, 1]}]}
    with pytest.raises(ValueError, match="one each"):
        resolve_routes(cfg, _sig(1))


def test_a_deferred_leg_finds_the_month_it_was_deferred_on():
    """_route_for searches the candidates, not just the head: a leg held
    on the third month has to come back to that month, and the route's own
    month_slot describes only the first."""
    from app.autonomous_copy_engine import AutonomousCopyEngine

    engine = AutonomousCopyEngine.__new__(AutonomousCopyEngine)
    engine.slave_config = _chain_cfg()
    route = engine._route_for(_sig(1), "MGC", 2)
    assert route is not None, "the third month was unreachable"
    assert (route.target, route.month_slot) == ("MGC", 2)


def test_an_opposing_leg_never_reaches_a_different_instrument():
    """The safety property the old `overflowable=False` carried.

    The long-side proxies here are LONG-ONLY levered ETFs: a short that
    overflowed onto one would open the position being refused, on a
    ticker that cannot hold it. With no second month to walk to, the
    chain stops rather than finding somewhere else to break the rule.
    """
    broker, _, _ = _run(
        _chain_cfg(netting={"max_legs": 1, "allow_opposing": False},
                   targets=("MGC", "UGL"), slots=(0, 0)),
        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [o["symbol"] for o in broker.opened] == ["MGC"], (
        "the short overflowed onto the ETF instead of being refused"
    )


def test_it_walks_the_months_but_stops_before_the_etf():
    """Both halves at once: the short takes the next month, and the ETF
    behind it is still out of reach."""
    broker, _, _ = _run(
        _chain_cfg(netting={"max_legs": 1, "allow_opposing": False}),
        [_sig(1, "BUY"), _sig(2, "SELL"), _sig(3, "SELL")])
    opened = [(o["symbol"], o["month_slot"], o["direction"]) for o in broker.opened]
    assert opened == [("MGC", 0, "BUY"), ("MGC", 1, "SELL"), ("MGC", 2, "SELL")]


# ---------------- allow_opposing TURNS THE WALK OFF --------------------
#
# The month walk is triggered BY the opposing refusal, so the two
# settings are alternatives rather than companions:
#
#     allow_opposing false  ->  refuse on this contract, walk to the next
#                               month, two positions with their own stops
#     allow_opposing true   ->  no refusal, no walk, both legs on month 0,
#                               netted against each other on the broker
#
# Worth pinning because "allow opposing" READS like the setting that
# permits holding opposing legs, and on a netting account it is the one
# that stops them being held apart.


def test_allow_opposing_puts_both_legs_on_one_contract():
    """The chain offers three months and neither leg leaves the first."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 2, "allow_opposing": True}),
                        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [(o["month_slot"], o["direction"]) for o in broker.opened] == [
        (0, "BUY"), (0, "SELL"),
    ], "the opposing leg walked, so allow_opposing did not take effect"


def test_refusing_them_is_what_separates_them():
    """The same signals, the same chain, the setting flipped."""
    broker, _, _ = _run(_chain_cfg(netting={"max_legs": 2, "allow_opposing": False}),
                        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [(o["month_slot"], o["direction"]) for o in broker.opened] == [
        (0, "BUY"), (1, "SELL"),
    ]


def test_without_months_configured_there_is_nowhere_to_walk():
    """And then refusing is all it does: one leg is simply declined. This
    is the state every live slave is in today -- every route is a single
    month_slot 0."""
    broker, _, _ = _run(_cfg(slots=(0,), netting={"max_legs": 2, "allow_opposing": False}),
                        [_sig(1, "BUY"), _sig(2, "SELL")])
    assert [o["direction"] for o in broker.opened] == ["BUY"]
