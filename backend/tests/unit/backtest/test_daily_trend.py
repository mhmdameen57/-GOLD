"""Daily trend (channel breakout): the rule itself, causality, pre-filter consistency."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.strategies import DailyTrend
from app.strategies.base import BarContext, FeatureView
from tests.unit.analysis.helpers import random_walk

I18N = Path(__file__).resolve().parents[4] / "frontend" / "assets" / "i18n" / "ar.json"
FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)


def daily(closes: np.ndarray) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=len(closes), freq="1D", tz="UTC", name="time")
    opens = np.concatenate([[closes[0]], closes[:-1]])
    return pd.DataFrame(
        {
            "open": opens,
            "high": np.maximum(opens, closes) + 1,
            "low": np.minimum(opens, closes) - 1,
            "close": closes,
        },
        index=idx,
    )


def votes(strategy: DailyTrend, frame: pd.DataFrame) -> list[tuple[int, str]]:
    feats = strategy.prepare({"D1": frame})
    view = FeatureView(feats)
    return [
        (int(i), v.direction)
        for i in np.flatnonzero(strategy.candidates(feats))
        if (v := strategy.evaluate(BarContext(view, i)))
    ]


def test_breakout_above_the_channel_in_an_uptrend_buys() -> None:
    # 150 flat-ish days, then a clean break higher on day 150.
    rng = np.random.default_rng(1)
    base = 1800 + np.cumsum(rng.normal(0.3, 2.0, 150))
    closes = np.concatenate([base, [base[-20:].max() + 15]])
    s = DailyTrend()
    got = votes(s, daily(closes))
    assert (150, "BUY") in got
    feats = s.prepare({"D1": daily(closes)})
    v = s.evaluate(BarContext(FeatureView(feats), 150))
    assert v is not None
    assert v.stop_loss == pytest.approx(v.entry - 2.0 * feats["atr"].iloc[150], abs=1e-3)
    assert v.take_profits[0] == pytest.approx(v.entry + 2.0 * v.risk, abs=1e-3)
    assert [r.code for r in v.reasons] == ["channel_breakout", "trend_up"]


def test_trend_filter_blocks_a_breakout_against_the_long_trend() -> None:
    down = np.linspace(2200, 1800, 150)  # long decline: EMA100 far above price
    closes = np.concatenate([down, [down[-20:].max() + 5]])  # short-term break higher
    assert all(d != "BUY" or i != 150 for i, d in votes(DailyTrend(), daily(closes)))
    assert (150, "BUY") in votes(DailyTrend({"trend_ema": 0}), daily(closes))


def test_prefilter_matches_evaluate_and_no_lookahead() -> None:
    d1 = random_walk(1500, seed=21, freq="1D")[["open", "high", "low", "close"]]
    s = DailyTrend()
    feats = s.prepare({"D1": d1})
    view, mask = FeatureView(feats), s.candidates(feats)
    for i in range(s.warmup, len(feats)):
        if not mask[i]:
            assert s.evaluate(BarContext(view, i)) is None

    cut = d1.index[1100]
    base = run_backtest(s, feats, FREE, EngineConfig())
    changed = d1.copy()
    changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.1
    other = run_backtest(s, s.prepare({"D1": changed}), FREE, EngineConfig())
    before = lambda r: [t.to_dict() for t in r.trades if t.exit_time < cut]  # noqa: E731
    assert before(base) and before(base) == before(other)


def test_reason_codes_are_translated() -> None:
    reasons = json.loads(I18N.read_text(encoding="utf-8"))["reason"]
    assert {"channel_breakout", "trend_up", "trend_down"} <= set(reasons)


def test_trailing_exit_lets_the_trend_run_and_exits_on_the_channel_low() -> None:
    from app.backtest.engine import EngineConfig as Config

    rng = np.random.default_rng(3)
    flat = 1800 + np.cumsum(rng.normal(0, 1.5, 150))
    trend = flat[-1] + np.cumsum(np.full(80, 6.0))  # a long, steady trend
    crash = trend[-1] - np.cumsum(np.full(20, 12.0))
    frame = daily(np.concatenate([flat, trend, crash]))
    s = DailyTrend()
    feats = s.prepare({"D1": frame})
    trail = run_backtest(s, feats, FREE, Config(exit_mode="trail"))
    fixed = run_backtest(s, feats, FREE, Config(exit_mode="partial"))
    trend_start = feats.index[150]
    ride = next(t for t in trail.trades if t.entry_time >= trend_start)  # the trend's trade
    assert ride.direction == "BUY" and ride.exits[-1].reason == "trail"
    assert ride.r_multiple > 5  # rode most of the trend
    capped = max(t.r_multiple for t in fixed.trades if t.entry_time >= trend_start)
    assert ride.r_multiple > capped  # fixed targets stop at 4R
    # Causal: the stop used on the exit bar is the highest channel low known the bar before.
    entry_i = feats.index.get_loc(ride.entry_time)
    exit_i = feats.index.get_loc(ride.exits[-1].time)
    stop = max(ride.stop_loss, feats["trail_long"].iloc[entry_i:exit_i].max())
    assert ride.exits[-1].price == pytest.approx(min(stop, feats["open"].iloc[exit_i]))


def test_trail_mode_requires_the_trailing_columns() -> None:
    from app.backtest.engine import EngineConfig as Config
    from app.strategies import LondonBreakout

    frame = daily(np.linspace(1800, 1900, 300))
    with pytest.raises(ValueError, match="trail_long"):
        run_backtest(LondonBreakout(), frame, FREE, Config(exit_mode="trail"))
