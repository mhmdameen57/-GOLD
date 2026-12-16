from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.risk.limits import (
    AccountSnapshot,
    RiskSettings,
    check_signal,
    next_reset,
    trading_day_start,
    trading_week_start,
)
from app.risk.profit_lock import ProfitLock
from app.signals.aggregator import WeightedVote, aggregate
from app.signals.filters import NewsEvent, news_filter, spread_filter
from app.signals.health import rolling_health
from app.signals.lifecycle import TERMINAL, InvalidTransitionError, can_transition, check_transition
from app.signals.outcomes import MAX_HOLD, OutcomeState, step
from app.strategies.base import Reason, Vote


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)  # type: ignore[misc]


# --- Lifecycle (P3-T01) ---------------------------------------------------------------------

ALLOWED = [
    ("candidate", "active"),
    ("candidate", "rejected"),
    ("active", "expired"),
    ("active", "cancelled"),
    ("active", "executed"),
    ("executed", "open"),
    ("executed", "failed"),
    ("open", "partially_closed"),
    ("open", "closed"),
    ("partially_closed", "closed"),
]


@pytest.mark.parametrize(("a", "b"), ALLOWED)
def test_allowed_transitions(a: str, b: str) -> None:
    check_transition(a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("active", "closed"),
        ("rejected", "active"),
        ("expired", "active"),
        ("closed", "open"),
        ("candidate", "executed"),
        ("open", "active"),
        ("unknown", "active"),
    ],
)
def test_forbidden_transitions(a: str, b: str) -> None:
    assert not can_transition(a, b)
    with pytest.raises(InvalidTransitionError, match=f"from '{a}' to '{b}'"):
        check_transition(a, b)


def test_terminal_states() -> None:
    assert TERMINAL == {"rejected", "expired", "cancelled", "failed", "closed"}


# --- Aggregator (P3-T02) ---------------------------------------------------------------------


def vote(direction: str, conf: float, entry: float = 100.0) -> Vote:
    stop = entry - 1 if direction == "BUY" else entry + 1
    tps = (entry + 1.5, entry + 3) if direction == "BUY" else (entry - 1.5, entry - 3)
    return Vote(direction, entry, stop, tps, conf, (Reason(f"r_{direction}_{conf}"),))  # type: ignore[arg-type]


def test_single_vote_passes_threshold() -> None:
    d = aggregate([WeightedVote("a", 1, vote("BUY", 0.62))], 0.6)
    assert d and d.direction == "BUY" and d.confidence == 0.62 and d.primary.strategy == "a"


def test_below_threshold_is_dropped() -> None:
    assert aggregate([WeightedVote("a", 1, vote("BUY", 0.55))], 0.6) is None


def test_opposing_votes_cancel_and_weights_matter() -> None:
    both = [WeightedVote("a", 1, vote("BUY", 0.7)), WeightedVote("b", 1, vote("SELL", 0.7))]
    assert aggregate(both, 0.0) is None  # net zero
    weighted = [WeightedVote("a", 3, vote("BUY", 0.8)), WeightedVote("b", 1, vote("SELL", 0.8))]
    d = aggregate(weighted, 0.3)
    assert d and d.direction == "BUY" and d.confidence == pytest.approx((3 * 0.8 - 0.8) / 4)
    assert [r.code for r in d.reasons] == ["r_BUY_0.8"]  # only the winning side's reasons


def test_primary_is_strongest_same_side_vote() -> None:
    votes = [
        WeightedVote("weak", 1, vote("BUY", 0.6, 100)),
        WeightedVote("strong", 1, vote("BUY", 0.9, 101)),
    ]
    d = aggregate(votes, 0.5)
    assert d and d.primary.strategy == "strong" and d.vote.entry == 101


def test_macro_shift_is_capped() -> None:
    v = [WeightedVote("a", 1, vote("BUY", 0.62))]
    assert aggregate(v, 0.6, macro_score=5).confidence == pytest.approx(0.72)  # type: ignore[union-attr]
    assert aggregate(v, 0.6, macro_score=-1) is None  # 0.52 < 0.6
    sell = aggregate([WeightedVote("a", 1, vote("SELL", 0.62))], 0.6, macro_score=-1)
    assert sell and sell.confidence == pytest.approx(0.72)  # bearish macro supports sells


def test_zero_weight_and_empty() -> None:
    assert aggregate([], 0) is None
    assert aggregate([WeightedVote("a", 0, vote("BUY", 0.9))], 0) is None


# --- Filters (P3-T04/05) ---------------------------------------------------------------------

T = utc(2024, 1, 5, 13, 0)


@pytest.mark.parametrize(
    ("delta_min", "impact", "country", "blocked"),
    [
        (20, "high", "USD", True),
        (-25, "high", "USD", True),
        (40, "high", "USD", False),
        (10, "medium", "USD", False),
        (10, "high", "EUR", False),
    ],
)
def test_news_filter(delta_min: int, impact: str, country: str, blocked: bool) -> None:
    events = [NewsEvent(T + timedelta(minutes=delta_min), country, "NFP", impact)]
    hit = news_filter(events, T, 30, ["USD"])
    assert (hit is not None) is blocked
    if blocked:
        assert hit[0] == "FILTER_NEWS" and hit[1].title == "NFP"  # type: ignore[index]
    assert news_filter(events, T, 0, ["USD"]) is None  # disabled


def test_spread_filter() -> None:
    assert spread_filter(0.61, 0.30, 2) == "FILTER_SPREAD"
    assert spread_filter(0.60, 0.30, 2) is None
    assert spread_filter(None, 0.30, 2) is None  # unknown spread never blocks
    assert spread_filter(5, 0.30, 0) is None


# --- Risk limits (P3-T07) — full coverage of app.risk ------------------------------------

SETTINGS = RiskSettings(D("1"), D("3"), D("6"), 2, D("1.5"))


def acct(
    balance: str = "10000", today: str = "0", week: str = "0", floating: str = "0", open_: int = 0
) -> AccountSnapshot:
    return AccountSnapshot(D(balance), D(today), D(week), D(floating), open_)


def check(a: AccountSnapshot, *, rr: str = "1.5", kill: bool = False, stop: str = "2640"):  # type: ignore[no-untyped-def]
    return check_signal(
        a, SETTINGS, entry=D("2650"), stop=D(stop), risk_reward=D(rr), kill_switch=kill
    )


def test_approved_with_size() -> None:
    r = check(acct())
    assert r.approved and r.reason is None and r.lots == D("0.10") and r.risk_amount == D("100.00")


@pytest.mark.parametrize(
    ("account", "kwargs", "reason"),
    [
        (acct(), {"kill": True}, "KILL_SWITCH"),
        (
            acct(balance="9400", week="-600", today="-100"),
            {},
            "RISK_WEEKLY_LIMIT",
        ),  # 600/10000 = 6 %
        (
            acct(balance="9700", today="-300", week="-300"),
            {},
            "RISK_DAILY_LIMIT",
        ),  # 300/10000 = 3 %
        (acct(balance="10000", floating="-300"), {}, "RISK_DAILY_LIMIT"),  # floating counts too
        (acct(open_=2), {}, "RISK_MAX_OPEN"),
        (acct(), {"rr": "1.49"}, "RISK_MIN_RR"),
        (acct(balance="10000", floating="-10000"), {}, "RISK_WEEKLY_LIMIT"),
        (acct(balance="50"), {}, "RISK_BELOW_MIN_LOT"),
    ],
)
def test_rejections_in_order(account: AccountSnapshot, kwargs: dict, reason: str) -> None:  # type: ignore[type-arg]
    r = check(account, **kwargs)
    assert not r.approved and r.reason == reason and r.lots == 0


def test_losses_just_below_limits_pass() -> None:
    assert check(acct(balance="9701", today="-299", week="-299")).approved


def test_no_equity() -> None:
    settings = RiskSettings(D("1"), D("100"), D("100"), 2, D("0"))
    r = check_signal(
        acct(balance="-5"),
        settings,
        entry=D("2650"),
        stop=D("2640"),
        risk_reward=D("2"),
        kill_switch=False,
    )
    assert r.reason == "RISK_NO_EQUITY"


def test_risk_settings_cap() -> None:
    with pytest.raises(ValueError, match="risk_percent"):
        RiskSettings(D("2.5"), D("3"), D("6"), 2, D("1.5"))


@pytest.mark.parametrize(
    ("now", "day_start"),
    [
        (utc(2024, 1, 3, 12), utc(2024, 1, 2, 22)),  # winter: day starts 22:00 UTC (17:00 NY)
        (utc(2024, 1, 3, 22, 30), utc(2024, 1, 3, 22)),
        (utc(2024, 7, 3, 12), utc(2024, 7, 2, 21)),  # summer: 21:00 UTC
    ],
)
def test_trading_day_boundaries(now: datetime, day_start: datetime) -> None:
    assert trading_day_start(now) == day_start
    assert next_reset(now) == day_start + timedelta(days=1)


def test_trading_week_boundaries() -> None:
    assert trading_week_start(utc(2024, 1, 5, 12)) == utc(2023, 12, 31, 22)
    assert next_reset(utc(2024, 1, 5, 12), daily=False) == utc(2024, 1, 7, 22)


# --- Outcomes & health ------------------------------------------------------------------------

SIG_CLOSE = utc(2024, 1, 3, 10)


def run(
    bars: list[tuple[float, float, float, float]],
    direction: str = "BUY",
    tps=(101.5, 103),
    stop=99.0,
    spread=0.0,
    lock=None,
):  # type: ignore[no-untyped-def]
    state = OutcomeState()
    for i, (o, h, lo, c) in enumerate(bars):
        res = step(
            state,
            direction=direction,
            stop_loss=stop,
            take_profits=list(tps),
            signal_close=SIG_CLOSE,
            candle_time=SIG_CLOSE + timedelta(minutes=i),
            o=o,
            h=h,
            lo=lo,
            c=c,
            spread=spread,
            lock=lock,
        )
        if res:
            return res, state
    return None, state


def test_outcome_sl() -> None:
    res, _ = run([(100, 100.2, 98.5, 98.8)])
    assert res and (res.outcome, res.result_r) == ("sl", -1.0)


def test_outcome_tp1_then_breakeven() -> None:
    res, state = run([(100, 101.6, 99.9, 101.4), (101.4, 101.5, 99.9, 100.1)])
    assert res and res.outcome == "be" and res.result_r == pytest.approx(0.75)
    assert [e["reason"] for e in state.exits] == ["tp1", "be"]


BE = {"lock": ProfitLock(((1.25, 0.5),))}


def test_outcome_profit_locked_before_tp1() -> None:
    # +1.3 R without TP1 (1.5 R), then back: the stop locked at +0.5 R closes it
    res, state = run([(100, 101.3, 99.9, 101.2), (101.2, 101.2, 100.3, 100.4)], **BE)
    assert res and res.outcome == "be" and res.result_r == pytest.approx(0.5)
    assert state.exits[0]["price"] == 100.5
    # the same candles without the rule: still running
    assert run([(100, 101.3, 99.9, 101.2), (101.2, 101.2, 100.3, 100.4)])[0] is None


def test_outcome_tp1_keeps_the_locked_stop() -> None:
    bars = [(100, 101.3, 99.9, 101.2), (101.2, 101.6, 100.9, 101.4), (101.4, 101.5, 100.4, 100.45)]
    res, _ = run(bars, **BE)
    assert res and res.outcome == "be"
    assert res.result_r == pytest.approx(0.5 * 1.5 + 0.5 * 0.5)  # not back to break-even


def test_outcome_profit_lock_short() -> None:
    bars = [(100, 100.1, 98.7, 98.8), (98.8, 99.6, 98.8, 99.5)]
    res, _ = run(bars, direction="SELL", tps=(98.5, 97), stop=101.0, **BE)
    assert res and res.outcome == "be" and res.result_r == pytest.approx(0.5)


def test_outcome_profit_lock_in_pips() -> None:
    # 12 pips ($1.2) in profit → stop to +6 pips ($0.6): +0.6 R on a $1 risk
    bars = [(100, 101.25, 99.9, 101.2), (101.2, 101.2, 100.5, 100.55)]
    res, _ = run(bars, lock=ProfitLock(((12, 6),), "pips"))
    assert res and res.outcome == "be" and res.result_r == pytest.approx(0.6)


def test_profit_lock_levels_and_steps() -> None:
    lock = ProfitLock(((50, 0), (100, 50)), "pips", trail=True)
    assert [lock.locked(p) for p in (49, 50, 99, 100, 149, 150, 260)] == [
        None,
        0,
        0,
        50,
        50,
        100,
        200,
    ]
    assert ProfitLock(((50, 0), (100, 50)), "pips").locked(400) == 50  # no steps: level 2 only
    assert ProfitLock(((60, 20),), "pips", trail=True).locked(150) == 100  # 1 level: step 40
    for bad in [((50, 50),), ((100, 50), (80, 60)), ((50, 20), (100, 10))]:
        with pytest.raises(ValueError):
            ProfitLock(bad, "pips")
    old = ProfitLock.from_dict({"trigger": 400, "amount": 200, "unit": "pips"})  # 1-level format
    assert old == ProfitLock(((400, 200),), "pips")


def test_outcome_tp2_same_bar_and_single_target() -> None:
    res, _ = run([(100, 103.5, 99.9, 103.2)])
    assert res and res.outcome == "tp2" and res.result_r == pytest.approx(2.25)
    res, _ = run([(100, 101.6, 99.9, 101.4)], tps=(101.5,))
    assert res and res.outcome == "tp1" and res.result_r == pytest.approx(1.5)


def test_outcome_short_uses_ask_and_gap() -> None:
    res, _ = run(
        [(100, 100.85, 99.9, 100.5)], direction="SELL", tps=(98.5, 97), stop=101.0, spread=0.2
    )
    assert res and res.outcome == "sl"
    res, _ = run([(98.5, 99, 98, 98.8)])  # entry gaps below the stop
    assert res and res.outcome == "none"


def test_outcome_timeout() -> None:
    state = OutcomeState()
    res = step(
        state,
        direction="BUY",
        stop_loss=99,
        take_profits=[105, 110],
        signal_close=SIG_CLOSE,
        candle_time=SIG_CLOSE + MAX_HOLD,
        o=100,
        h=100.5,
        lo=99.5,
        c=100.5,
        spread=0,
    )
    assert res and res.outcome == "timeout" and res.result_r == pytest.approx(0.5)
    assert OutcomeState.from_dict(state.to_dict()) == state


def run_rules(bars, *, time_stop=None, trail=False, **kw):  # type: ignore[no-untyped-def]
    """`run` with the strategy's exit rules fixed in the state, as tracking does at entry."""
    state = OutcomeState(time_stop_minutes=time_stop, trail=trail)
    for i, (o, h, lo, c) in enumerate(bars):
        res = step(
            state,
            direction=kw.get("direction", "BUY"),
            stop_loss=kw.get("stop", 99.0),
            take_profits=list(kw.get("tps", (101.5, 103))),
            signal_close=SIG_CLOSE,
            candle_time=SIG_CLOSE + timedelta(minutes=i),
            o=o,
            h=h,
            lo=lo,
            c=c,
            spread=kw.get("spread", 0.0),
        )
        if res:
            return res, state
    return None, state


FLAT_M1 = (100, 100.3, 99.8, 100.1)


def test_outcome_time_stop_closes_before_tp1_at_the_candle_close() -> None:
    """S0-1: 3 minutes allowed → closed at the close of the 3rd candle, as the backtest does."""
    res, state = run_rules([FLAT_M1, FLAT_M1, (100.1, 100.4, 99.9, 100.4), FLAT_M1], time_stop=3)
    assert res and res.outcome == "timeout" and res.result_r == pytest.approx(0.4)
    assert (
        len(state.exits) == 1
        and state.exits[0]["time"] == (SIG_CLOSE + timedelta(minutes=2)).isoformat()
    )


def test_outcome_time_stop_ignored_after_tp1() -> None:
    bars = [(100, 101.6, 99.9, 101.4)] + [(101.4, 101.5, 101.0, 101.2)] * 5
    res, _ = run_rules(bars, time_stop=2)
    assert res is None  # TP1 reached: the time stop no longer applies


def test_outcome_trail_after_tp1_like_the_live_monitor() -> None:
    """S0-1: half at TP1, then the stop 1 R under the best bid; TP2 (103) is not a target."""
    bars = [
        (100, 101.6, 99.9, 101.5),  # TP1: stop to max(BE, 101.6 - 1) = 100.6
        (101.5, 104.0, 101.4, 103.9),  # past TP2: still open, stop to 103.0
        (103.9, 104.2, 102.8, 103.0),  # 103.0 hit
    ]
    res, state = run_rules(bars, trail=True)
    assert res and res.outcome == "tp1"
    assert [e["reason"] for e in state.exits] == ["tp1", "trail"]
    assert res.result_r == pytest.approx(0.5 * 1.5 + 0.5 * 3.0)
    # without the rule the same candles take TP2
    res, _ = run_rules(bars)
    assert res and res.outcome == "tp2"


def test_outcome_trail_above_break_even_or_at_it() -> None:
    bars = [(100, 101.5, 99.9, 101.4), (101.4, 101.45, 99.8, 99.9)]  # trailed stop 100.5 hit
    res, state = run_rules(bars, trail=True)
    assert res and res.outcome == "tp1" and state.exits[-1]["price"] == 100.5
    # TP1 at 0.8 R: the best bid minus 1 R is under the entry, so the stop stays at break-even
    near = [(100, 100.9, 99.9, 100.85), (100.85, 100.9, 99.5, 99.6)]
    res, state = run_rules(near, trail=True, tps=(100.8, 103))
    assert res and res.outcome == "be" and state.exits[-1]["reason"] == "be"
    assert res.result_r == pytest.approx(0.5 * 0.8)


def test_exit_rules_fixed_from_the_strategy() -> None:
    from app.signals.tracking import fix_exit_rules

    state = OutcomeState()
    fix_exit_rules(state, "ai_scalper")
    assert state.time_stop_minutes == 36 * 5 and state.trail is True
    other = OutcomeState()
    fix_exit_rules(other, "london_breakout")
    assert other.trail is False


def test_rolling_health() -> None:
    assert rolling_health([1, -1], 40, 1.0).healthy  # window not full
    bad = [-1.0] * 25 + [0.75] * 15
    h = rolling_health(bad, 40, 1.0)
    assert not h.healthy and h.samples == 40 and h.profit_factor == pytest.approx(0.45)
    assert rolling_health([2.25] * 40, 40, 1.0).profit_factor is None
    assert rolling_health([1.5] * 20 + [-1] * 20, 40, 1.0).healthy
