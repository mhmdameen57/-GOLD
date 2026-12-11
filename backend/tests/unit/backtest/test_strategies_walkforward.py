import itertools

import numpy as np
import pandas as pd
import pytest

from app.analysis.context import attach_higher
from app.backtest.engine import EngineConfig, run_backtest
from app.backtest.walk_forward import MAX_GRID, expand_grid, walk_forward
from app.data.resample import resample
from app.strategies import REGISTRY, LondonBreakout, TrendPullback, get_strategy
from app.strategies.base import BarContext, FeatureView, Reason, Vote
from tests.unit.analysis.helpers import random_walk

# --- Multi-timeframe join ---------------------------------------------------------


def test_higher_timeframe_values_appear_only_after_the_bar_closes() -> None:
    h1 = random_walk(48, freq="1h")
    h1.index = pd.date_range("2024-01-08 00:00", periods=48, freq="1h", tz="UTC", name="time")
    h4 = resample(h1, "H4")
    h4["marker"] = np.arange(len(h4), dtype=float)
    out = attach_higher(h1, "H1", h4, "H4", ["marker"], "h4_")
    # Winter H4 buckets open 22,02,06… UTC. The bucket opened 02:00 closes at 06:00, so its value
    # is first visible on the H1 bar 05:00 (which closes at 06:00) — never on 02:00–04:00.
    at = out["h4_marker"]
    idx_0200 = h4.index.get_loc(pd.Timestamp("2024-01-08 02:00", tz="UTC"))
    assert at.loc["2024-01-08 04:00"] == idx_0200 - 1
    assert at.loc["2024-01-08 05:00"] == idx_0200


# --- Registry & votes -----------------------------------------------------------


def test_registry_and_params_validation() -> None:
    assert set(REGISTRY) >= {"trend_pullback", "london_breakout"}
    s = get_strategy("trend_pullback", {"rsi_low": 35})
    assert s.params.rsi_low == 35
    with pytest.raises(KeyError):
        get_strategy("nope")
    with pytest.raises(ValueError):  # unknown parameter
        get_strategy("trend_pullback", {"typo": 1})


def test_vote_rejects_stop_on_the_wrong_side() -> None:
    with pytest.raises(ValueError):
        Vote("BUY", 100, 101, (102,), 0.7, (Reason("x"),))
    with pytest.raises(ValueError):
        Vote("SELL", 100, 99, (98,), 0.7, (Reason("x"),))
    assert Vote("BUY", 100, 99, (101.5, 103), 0.7, ()).risk_reward == pytest.approx(1.5)


def test_bar_context_cannot_look_ahead() -> None:
    view = FeatureView(random_walk(5))
    ctx = BarContext(view, 2)
    assert ctx.get("close", 1) == view.cols["close"][1]
    with pytest.raises(ValueError):
        ctx.get("close", -1)


# --- Trend pullback ---------------------------------------------------------------


def test_trend_pullback_votes_are_consistent() -> None:
    h1 = random_walk(8000, seed=11)
    strat = TrendPullback()
    feats = strat.prepare({"H1": h1, "H4": resample(h1, "H4")})
    view = FeatureView(feats)
    votes = [
        v
        for i in np.flatnonzero(strat.candidates(feats))
        if (v := strat.evaluate(BarContext(view, i)))
    ]
    assert votes, "a long random walk should produce some pullback signals"
    for v in votes:
        risk = v.risk
        sign = 1 if v.direction == "BUY" else -1
        assert v.take_profits[0] == pytest.approx(v.entry + sign * 1.5 * risk, abs=1e-3)
        assert v.take_profits[1] == pytest.approx(v.entry + sign * 3.0 * risk, abs=1e-3)
        assert 0.6 <= v.confidence <= 0.75
        assert {r.code for r in v.reasons} >= {"pullback_ema", "rsi_pullback"}


def test_candidates_mask_matches_evaluate() -> None:
    """The vectorised pre-filter must never hide a bar that evaluate() would trade."""
    h1 = random_walk(3000, seed=5)
    strat = TrendPullback()
    feats = strat.prepare({"H1": h1, "H4": resample(h1, "H4")})
    view = FeatureView(feats)
    mask = strat.candidates(feats)
    for i in range(strat.warmup, len(feats)):
        if not mask[i]:
            assert strat.evaluate(BarContext(view, i)) is None


# --- London breakout ----------------------------------------------------------------


def london_day(break_up: bool = True, asia_width: float = 6.0) -> dict[str, pd.DataFrame]:
    """20 flat days for ATR, then a day with a clean Asian range and a 07:30 breakout."""
    idx = pd.date_range("2024-01-02", "2024-01-31 23:45", freq="15min", tz="UTC", name="time")
    price = np.full(len(idx), 2000.0)
    df = pd.DataFrame(
        {"open": price, "high": price + 2, "low": price - 2, "close": price, "volume": 1.0},
        index=idx,
    )
    day = idx.normalize() == pd.Timestamp("2024-01-31", tz="UTC")
    asia = day & (idx.hour < 6)
    df.loc[asia, "high"] = 2000 + asia_width / 2
    df.loc[asia, "low"] = 2000 - asia_width / 2
    brk = day & (idx.hour == 7) & (idx.minute == 30)
    level = 2000 + (asia_width / 2 + 1) * (1 if break_up else -1)
    df.loc[brk, ["close", "high", "low"]] = [level, max(level, 2002), min(level, 1998)]
    later = day & ((idx.hour > 7) | ((idx.hour == 7) & (idx.minute > 30)))
    df.loc[later, ["open", "close"]] = level
    df.loc[later, "high"] = level + 1
    df.loc[later, "low"] = level - 1
    return {"M15": df, "D1": resample(df, "D1")}


@pytest.mark.parametrize("up", [True, False])
def test_london_breakout_signal(up: bool) -> None:
    strat = LondonBreakout()
    feats = strat.prepare(london_day(break_up=up))
    view = FeatureView(feats)
    votes = [
        (feats.index[i], strat.evaluate(BarContext(view, i)))
        for i in np.flatnonzero(strat.candidates(feats))
    ]
    votes = [(t, v) for t, v in votes if v]
    assert len(votes) == 1  # one trade per day, first break only
    t, v = votes[0]
    assert t == pd.Timestamp("2024-01-31 07:30", tz="UTC")
    assert v.direction == ("BUY" if up else "SELL")
    assert v.stop_loss == pytest.approx(2000.0)  # range midpoint
    assert v.reasons[0].params["side"] == ("high" if up else "low")


def test_london_breakout_range_filter() -> None:
    strat = LondonBreakout()
    feats = strat.prepare(london_day(asia_width=40))  # D1 ATR ≈ 4–6 → range far above 1.5 × ATR
    view = FeatureView(feats)
    assert not any(
        strat.evaluate(BarContext(view, i)) for i in np.flatnonzero(strat.candidates(feats))
    )


# --- Walk-forward ---------------------------------------------------------------------


def test_grid_guard() -> None:
    assert len(expand_grid({"a": [1, 2], "b": [3, 4, 5]})) == 6
    assert expand_grid({}) == [{}]
    with pytest.raises(ValueError, match="overfitting"):
        expand_grid({"a": list(range(MAX_GRID + 1))})


def test_walk_forward_windows_and_oos_only() -> None:
    h1 = random_walk(24 * 30 * 20, seed=9)  # ~20 months of hourly bars
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    start = h1.index[0]
    res = walk_forward(
        TrendPullback,
        frames,
        {"rsi_low": [35.0, 40.0]},
        start=start,
        end=h1.index[-1],
        train_months=12,
        test_months=3,
        min_trades=1,
    )
    # The last window is shorter (it ends with the data) and still counts (B2).
    assert [w.test_start for w in res.windows] == ["2023-01-03", "2023-04-03", "2023-07-03"]
    assert res.windows[-1].test_end == h1.index[-1].date().isoformat()
    # OOS trades all come from test windows.
    first_test = pd.Timestamp(res.windows[0].test_start, tz="UTC")
    assert all(t.signal_time >= first_test for t in res.oos_trades)
    assert res.oos_metrics.trades == len(res.oos_trades)
    assert all(w.params["rsi_low"] in (35.0, 40.0) for w in res.windows)
    # One account: never two trades at once, and no trade cut at a window edge.
    for a, b in itertools.pairwise(res.oos_trades):
        assert b.entry_time >= a.exit_time
    assert all("end" not in t.exit_reason for t in res.oos_trades[:-1])


def test_walk_forward_carries_the_balance_between_windows() -> None:
    h1 = random_walk(24 * 30 * 20, seed=9)
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    res = walk_forward(
        TrendPullback,
        frames,
        {"rsi_low": [35.0, 40.0]},
        start=h1.index[0],
        end=h1.index[-1],
        min_trades=1,
    )
    first = [t for t in res.oos_trades if t.signal_time < pd.Timestamp("2023-04-03", tz="UTC")]
    second = [t for t in res.oos_trades if t.signal_time >= pd.Timestamp("2023-04-03", tz="UTC")]
    assert first and second
    balance = 10_000 + sum(t.pnl for t in first)
    assert res.windows[1].test_metrics["return_pct"] == pytest.approx(
        sum(t.pnl for t in second if t.signal_time < pd.Timestamp("2023-07-03", tz="UTC"))
        / balance
        * 100,
        abs=1e-3,
    )


def test_full_history_run_is_fast_enough() -> None:
    """NFR-04: 5 years of H1 in < 60 s. 5 y ≈ 30k H1 bars; we run 30k random-walk bars."""
    import time

    h1 = random_walk(30_000, seed=1)
    strat = TrendPullback()
    t0 = time.perf_counter()
    feats = strat.prepare({"H1": h1, "H4": resample(h1, "H4")})
    run_backtest(strat, feats, config=EngineConfig())
    assert time.perf_counter() - t0 < 60


@pytest.mark.parametrize(
    ("metrics", "passed"),
    [
        ({"profit_factor": 1.31, "max_drawdown_pct": 14.9, "trades": 30}, True),
        ({"profit_factor": 1.30, "max_drawdown_pct": 10.0, "trades": 100}, False),  # must be > 1.3
        ({"profit_factor": 2.00, "max_drawdown_pct": 15.0, "trades": 100}, False),  # must be < 15 %
        ({"profit_factor": 2.00, "max_drawdown_pct": 5.0, "trades": 29}, False),
        (
            {"profit_factor": None, "max_drawdown_pct": 0.0, "trades": 40},
            False,
        ),  # no losses ≠ proof
    ],
)
def test_eligibility_gate_boundaries(metrics: dict, passed: bool) -> None:  # type: ignore[type-arg]
    from app.backtest.metrics import eligibility

    result = eligibility(metrics)
    assert result is not None and result["passed"] is passed
    assert eligibility(None) is None


def test_walk_forward_keeps_fixed_params() -> None:
    h1 = random_walk(24 * 30 * 16, seed=9)
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    res = walk_forward(
        TrendPullback,
        frames,
        {"rsi_low": [35.0, 40.0]},
        base_params={"rr1": 2.0},
        start=h1.index[0],
        end=h1.index[-1],
        min_trades=1,
    )
    assert res.windows and all(w.params["rr1"] == 2.0 for w in res.windows)
