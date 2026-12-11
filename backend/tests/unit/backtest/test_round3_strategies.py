"""Research round 3 (M5/M15): New York open breakout and volatility squeeze breakout —
the rule on a hand-built day, pre-filter consistency, causality; and the capital report."""

import itertools

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.backtest.robustness import capital_needs
from app.data.resample import resample
from app.strategies import NYOpenBreakout, SqueezeBreakout
from app.strategies.base import BarContext, FeatureView, Strategy
from tests.unit.analysis.helpers import random_walk

FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)


def test_ny_breakout_uses_new_york_time_and_the_range_midpoint() -> None:
    # 2024-07-10 (US summer time): 09:30 New York = 13:30 UTC.
    idx = pd.date_range("2024-07-08", "2024-07-10 18:00", freq="5min", tz="UTC", name="time")
    m5 = pd.DataFrame({"open": 2000.0, "high": 2000.3, "low": 1999.7, "close": 2000.0}, index=idx)
    rng = pd.date_range("2024-07-10 13:30", periods=6, freq="5min", tz="UTC")
    m5.loc[rng, ["high", "low"]] = [2004.0, 1998.0]  # opening range 1998-2004
    brk = pd.Timestamp("2024-07-10 14:10", tz="UTC")
    m5.loc[brk, ["open", "high", "low", "close"]] = [2003.0, 2006.0, 2002.5, 2005.0]
    d1 = pd.DataFrame(
        {"open": 2000.0, "high": 2010.0, "low": 1990.0, "close": 2000.0},
        index=pd.date_range("2024-06-01", periods=40, freq="1D", tz="UTC", name="time"),
    )  # ATR 20: range width 6 = 0.3 ATR, tradable
    s = NYOpenBreakout()
    feats = s.prepare({"M5": m5, "D1": d1})
    view = FeatureView(feats)
    got = [
        (feats.index[i], v)
        for i in np.flatnonzero(feats["first_break"])
        if (v := s.evaluate(BarContext(view, int(i))))
    ]
    assert [(t, v.direction) for t, v in got] == [(brk, "BUY")]
    assert got[0][1].stop_loss == 2001.0  # midpoint of 1998-2004
    assert np.isnan(
        feats.loc[pd.Timestamp("2024-07-10 13:55", tz="UTC"), "or_high"]
    )  # not yet known


def _check_causal_and_prefilter(s: Strategy, frames: dict, cut_at: int, tf: str) -> None:  # type: ignore[type-arg]
    feats = s.prepare(frames)
    view, mask = FeatureView(feats), s.candidates(feats)
    assert mask.sum() > 5
    for i in range(s.warmup, len(feats)):
        if not mask[i]:
            assert s.evaluate(BarContext(view, i)) is None
    base_tf = frames[tf]
    cut = base_tf.index[cut_at]
    base = run_backtest(s, feats, FREE, EngineConfig())
    changed = base_tf.copy()
    changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.03
    other_frames = {k: (changed if k == tf else resample(changed, k)) for k in frames}
    other = run_backtest(s, s.prepare(other_frames), FREE, EngineConfig())
    before = lambda r: [t.to_dict() for t in r.trades if t.exit_time + pd.Timedelta(days=1) <= cut]  # noqa: E731
    assert before(base) and before(base) == before(other)


def test_ny_breakout_prefilter_and_causality() -> None:
    m5 = random_walk(288 * 120, seed=12, freq="5min")
    _check_causal_and_prefilter(
        NYOpenBreakout({"max_range_atr": 5.0}), {"M5": m5, "D1": resample(m5, "D1")}, 288 * 90, "M5"
    )


def test_squeeze_prefilter_and_causality() -> None:
    m15 = random_walk(96 * 150, seed=13, freq="15min")
    _check_causal_and_prefilter(SqueezeBreakout(), {"M15": m15}, 96 * 110, "M15")


def test_squeeze_fires_once_per_squeeze() -> None:
    """B3: closes outside the bands while the squeeze goes on are not new signals."""
    m15 = random_walk(96 * 150, seed=13, freq="15min")
    s = SqueezeBreakout()
    f = s.prepare({"M15": m15})
    hours = f.index.hour
    every_break = (
        (hours >= 7)
        & (hours < 20)
        & (f["squeeze_len"] >= 6)
        & ((f["close"] > f["bb_up"]) | (f["close"] < f["bb_dn"]))
    )
    fires = np.flatnonzero(f["fire"].to_numpy(dtype=bool))
    assert len(fires) > 5 and every_break.sum() > len(fires)  # the repeats were there
    for i, j in itertools.pairwise(fires):
        # Between two signals the squeeze ended (a bar outside it), and a new one formed.
        assert (f["squeeze_len"].iloc[i + 1 : j + 1] == 0).any()


def test_capital_needs_from_the_median_stop() -> None:
    m5 = random_walk(288 * 60, seed=14, freq="5min")
    s = NYOpenBreakout({"max_range_atr": 5.0})
    res = run_backtest(
        s, s.prepare({"M5": m5, "D1": resample(m5, "D1")}), FREE, EngineConfig(risk_percent=1.0)
    )
    need = capital_needs(res, 1.0)
    stops = [abs(t.entry_price - t.stop_loss) for t in res.trades]
    # 0.01 lot = 1 oz: a $d stop risks $d, so 1 % risk needs an account of 100 × d.
    assert need["min_balance_median"] == pytest.approx(round(float(np.median(stops)) * 100), abs=1)
