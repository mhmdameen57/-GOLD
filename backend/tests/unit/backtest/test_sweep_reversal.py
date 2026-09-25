"""Sweep and reverse: the rule on hand-built days, complementarity with the breakout,
pre-filter consistency and causality."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.data.resample import resample
from app.strategies import LondonBreakout, SweepReversal
from app.strategies.base import BarContext, FeatureView
from tests.unit.analysis.helpers import random_walk

I18N = Path(__file__).resolve().parents[4] / "frontend" / "assets" / "i18n" / "ar.json"
FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)
DAY = pd.Timestamp("2024-03-05", tz="UTC")  # a Tuesday


def frames(window_bars: list[tuple[float, float, float, float]]) -> dict:  # type: ignore[type-arg]
    """One quiet Asian session (range 1998–2002), then the given M15 bars from 07:00 UTC.
    D1 history with a 10-dollar daily range gives D1 ATR ≈ 10 (range width 4 is tradable)."""
    rows = {}
    for i in range(28):  # 00:00 … 06:45: oscillate inside 1998–2002
        mid = 2000 + (1.5 if i % 2 else -1.5)
        rows[DAY + pd.Timedelta(minutes=15 * i)] = (
            2000.0,
            max(mid, 2000) + 0.5,
            min(mid, 2000) - 0.5,
            mid,
        )
    rows[DAY + pd.Timedelta(hours=1, minutes=15)] = (2000.0, 2002.0, 1998.0, 2000.0)
    for j, bar in enumerate(window_bars):
        rows[DAY + pd.Timedelta(hours=7, minutes=15 * j)] = bar
    m15 = pd.DataFrame.from_dict(rows, orient="index", columns=["open", "high", "low", "close"])
    m15.index.name = "time"
    m15 = m15.sort_index()
    d1_idx = pd.date_range(
        DAY - pd.Timedelta(days=40), periods=40, freq="1D", tz="UTC", name="time"
    )
    d1 = pd.DataFrame(
        {"open": 2000.0, "high": 2005.0, "low": 1995.0, "close": 2000.0}, index=d1_idx
    )
    return {"M15": m15, "D1": d1}


def votes(strategy, f):  # type: ignore[no-untyped-def]
    feats = strategy.prepare(f)
    view = FeatureView(feats)
    # warmup is for real data; these hand-built days are short
    mask = np.array(feats["first_signal"].fillna(False).to_numpy(dtype=bool))
    return feats, [
        (feats.index[i], v)
        for i in np.flatnonzero(mask)
        if (v := strategy.evaluate(BarContext(view, i)))
    ]


def test_wick_above_the_asian_high_then_close_back_inside_sells() -> None:
    feats, got = votes(
        SweepReversal(),
        frames([(2001.5, 2004.0, 2001.0, 2001.2), (2001.2, 2001.5, 1999.0, 1999.5)]),
    )
    assert len(got) == 1
    time, vote = got[0]
    assert time == DAY + pd.Timedelta(hours=7) and vote.direction == "SELL"
    atr = feats.loc[time, "d1_atr"]
    assert vote.stop_loss == pytest.approx(2004.0 + 0.1 * atr, abs=1e-3)  # beyond the sweep
    assert vote.take_profits[0] == pytest.approx(vote.entry - 1.5 * vote.risk, abs=1e-3)
    assert [r.code for r in vote.reasons] == ["liquidity_sweep", "session_open"]


def test_a_close_above_the_range_is_a_breakout_not_a_sweep() -> None:
    bars = [(2001.5, 2004.0, 2001.0, 2003.0), (2003.0, 2003.2, 2000.5, 2001.0)]
    _, got = votes(SweepReversal(), frames(bars))
    assert got == []  # closed above first: london_breakout's case
    lb = LondonBreakout()
    feats = lb.prepare(frames(bars))
    view = FeatureView(feats)
    fired = [
        lb.evaluate(BarContext(view, i)) for i in np.flatnonzero(feats["first_break"].fillna(False))
    ]
    assert [v.direction for v in fired if v] == ["BUY"]  # the breakout strategy takes that day


def test_sweep_of_the_low_buys_and_only_one_signal_per_day() -> None:
    bars = [
        (1998.5, 1999.0, 1996.0, 1998.8),  # sweep below 1998, bullish close back inside → BUY
        (1998.8, 2004.0, 1998.5, 2001.0),  # later sweep of the high: ignored, one per day
        (2001.0, 2001.2, 1999.0, 1999.2),
    ]
    _, got = votes(SweepReversal(), frames(bars))
    assert [(t.hour, t.minute, v.direction) for t, v in got] == [(7, 0, "BUY")]


def test_sweeps_before_the_window_do_not_count() -> None:
    f = frames([(2000.0, 2000.5, 1999.5, 1999.8)])
    early = DAY + pd.Timedelta(hours=6, minutes=30)  # after Asia, before 07:00
    f["M15"].loc[early] = (2000.0, 2006.0, 1999.0, 1999.5)
    f["M15"] = f["M15"].sort_index()
    _, got = votes(SweepReversal(), f)
    assert got == []


def test_prefilter_matches_evaluate_and_no_lookahead() -> None:
    m15 = random_walk(96 * 200, seed=5, freq="15min")
    m15.index = pd.date_range("2024-01-01", periods=len(m15), freq="15min", tz="UTC", name="time")
    f = {"M15": m15, "D1": resample(m15, "D1")}
    s = SweepReversal()
    feats = s.prepare(f)
    view, mask = FeatureView(feats), s.candidates(feats)
    assert mask.sum() > 10
    for i in range(s.warmup, len(feats)):
        if not mask[i]:
            assert s.evaluate(BarContext(view, i)) is None

    cut = m15.index[96 * 150]
    base = run_backtest(s, feats, FREE, EngineConfig())
    changed = m15.copy()
    changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.03
    other = run_backtest(
        s, s.prepare({"M15": changed, "D1": resample(changed, "D1")}), FREE, EngineConfig()
    )
    bar = pd.Timedelta(days=1)  # D1 ATR of the cut day can differ: compare trades closed before
    before = lambda r: [t.to_dict() for t in r.trades if t.exit_time + bar <= cut]  # noqa: E731
    assert before(base) and before(base) == before(other)


def test_reason_is_translated() -> None:
    ar = json.loads(I18N.read_text(encoding="utf-8"))
    assert "liquidity_sweep" in ar["reason"] and "sweep_reversal" in ar["strategy"]
