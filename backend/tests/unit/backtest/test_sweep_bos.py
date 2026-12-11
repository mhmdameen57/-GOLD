"""M1 sweep + break of structure: the rule on a hand-built trend day, invalidation, causality,
pre-filter consistency; and the engine rules it relies on (time stop, daily guards)."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.data.resample import resample
from app.strategies import SweepBOS
from app.strategies.base import BarContext, FeatureView, Reason, Vote
from tests.unit.analysis.helpers import random_walk

FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)
START = pd.Timestamp("2024-03-04 00:00", tz="UTC")  # Monday
K = 3 * 1440 + 780  # Thursday 13:00 UTC: the sweep bar
RELAXED = {"atr_ratio_min": 0.0, "atr_ratio_max": 100.0}


def uptrend_with_setup(deeper_low: bool = False) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(2)
    n = 6000
    close = 2000 + 0.02 * np.arange(n) + rng.normal(0, 0.15, n)
    open_ = np.concatenate([[close[0]], close[:-1]])
    high, low = np.maximum(open_, close) + 0.2, np.minimum(open_, close) - 0.2
    level = close[K - 21]
    for t in range(K - 20, K):  # a quiet pause just under the trend
        wiggle = 0.3 if t % 2 else -0.3
        open_[t], close[t] = level, level + wiggle
        high[t], low[t] = level + 0.5 + max(wiggle, 0), level - 0.5 + min(wiggle, 0)
    open_[K], low[K], high[K], close[K] = level, level - 2.0, level + 0.6, level + 0.4  # sweep
    b = K + 1  # break of the pause's high
    open_[b], low[b], high[b], close[b] = level + 0.4, level + 0.2, level + 1.5, level + 1.3
    if deeper_low:
        low[b] = level - 2.5
    shift = close[b] + 0.02 - close[b + 1]
    close[b + 1 :] += shift
    open_[b + 1 :] += shift
    high[b + 1 :] += shift
    low[b + 1 :] += shift
    idx = pd.date_range(START, periods=n, freq="1min", name="time")
    m1 = pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": 5.0}, index=idx
    )
    return {"M1": m1, "M5": resample(m1, "M5"), "M15": resample(m1, "M15")}


def votes(strategy: SweepBOS, frames: dict[str, pd.DataFrame]) -> list[tuple[int, Vote]]:
    feats = strategy.prepare(frames)  # type: ignore[arg-type]
    view = FeatureView(feats)
    return [
        (int(i), v)
        for i in np.flatnonzero(strategy.candidates(feats))
        if (v := strategy.evaluate(BarContext(view, int(i))))
    ]


def test_sweep_then_break_in_an_uptrend_buys_on_the_break_bar() -> None:
    s = SweepBOS(RELAXED)
    got = votes(s, uptrend_with_setup())
    hits = [(i, v) for i, v in got if i == K + 1]
    assert hits, f"no signal on the break bar; got {[i for i, _ in got]}"
    _, v = hits[0]
    feats = s.prepare(uptrend_with_setup())  # type: ignore[arg-type]
    level = uptrend_with_setup()["M1"]["open"].iloc[K]
    assert v.direction == "BUY"
    assert v.stop_loss == pytest.approx(level - 2.0 - 0.15 * feats["atr"].iloc[K + 1], abs=1e-3)
    assert v.take_profits == pytest.approx((v.entry + v.risk, v.entry + 1.8 * v.risk), abs=1e-3)
    assert [r.code for r in v.reasons] == ["m1_sweep", "structure_break", "trend_up"]


def test_a_deeper_low_before_the_break_cancels_the_setup() -> None:
    got = votes(SweepBOS(RELAXED), uptrend_with_setup(deeper_low=True))
    assert all(i != K + 1 for i, _ in got)


def test_session_news_and_cost_filters() -> None:
    frames = uptrend_with_setup()
    outside = SweepBOS({**RELAXED, "session_start": 14})
    assert all(i != K + 1 for i, _ in votes(outside, frames))
    release = frames["M1"].index[K + 1] + pd.Timedelta(minutes=5)
    with_news = {**frames, "EVENTS": pd.DataFrame({"kind": ["fomc"]}, index=[release])}
    assert all(i != K + 1 for i, _ in votes(SweepBOS(RELAXED), with_news))
    too_tight = SweepBOS({**RELAXED, "assumed_spread": 2.0})  # 2.0 / 0.15 = 13.3 > the risk
    assert all(i != K + 1 for i, _ in votes(too_tight, frames))


def test_prefilter_matches_evaluate_and_no_lookahead() -> None:
    m1 = random_walk(20000, seed=9, freq="1min")
    frames = {"M1": m1, "M5": resample(m1, "M5"), "M15": resample(m1, "M15")}
    s = SweepBOS({**RELAXED, "session_start": 0, "session_end": 24, "use_vwap": False})
    feats = s.prepare(frames)  # type: ignore[arg-type]
    view, mask = FeatureView(feats), s.candidates(feats)
    assert mask.sum() > 20
    for i in range(s.warmup, len(feats)):
        if not mask[i]:
            assert s.evaluate(BarContext(view, i)) is None

    cut = m1.index[15000]
    cfg = EngineConfig(**SweepBOS.engine_overrides)
    base = run_backtest(s, feats, FREE, cfg)
    changed = m1.copy()
    changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.02
    other_frames = {"M1": changed, "M5": resample(changed, "M5"), "M15": resample(changed, "M15")}
    other = run_backtest(s, s.prepare(other_frames), FREE, cfg)  # type: ignore[arg-type]
    before = lambda r: [t.to_dict() for t in r.trades if t.exit_time + pd.Timedelta("15min") <= cut]  # noqa: E731
    assert before(base) and before(base) == before(other)


# --- Engine rules used by the strategy ----------------------------------------------------------


def _flat(n: int, drift: float = 0.0) -> pd.DataFrame:
    idx = pd.date_range("2024-03-05 13:00", periods=n, freq="1min", tz="UTC", name="time")
    close = 2000 + drift * np.arange(n)
    return pd.DataFrame(
        {"open": close, "high": close + 0.05, "low": close - 0.05, "close": close}, index=idx
    )


def _every(bars: list[int], stop: float = 5.0) -> SimpleNamespace:
    def evaluate(ctx: BarContext) -> Vote:
        c = float(ctx.get("close"))
        return Vote("BUY", c, c - stop, (c + stop, c + 2 * stop), 0.6, (Reason("x"),))

    return SimpleNamespace(candidates=lambda f: np.isin(np.arange(len(f)), bars), evaluate=evaluate)


def test_time_stop_closes_before_1r_only() -> None:
    res = run_backtest(_every([0]), _flat(60), FREE, EngineConfig(time_stop_bars=10))  # type: ignore[arg-type]
    [t] = res.trades
    assert t.exits[-1].reason == "time"
    assert (t.exits[-1].time - t.entry_time) == pd.Timedelta(minutes=9)
    rising = run_backtest(
        _every([0], stop=1.0), _flat(60, drift=0.5), FREE, EngineConfig(time_stop_bars=10)
    )  # type: ignore[arg-type]
    assert rising.trades[0].exits[0].reason == "tp1"  # reached +1R: no time stop


def test_daily_guards_block_new_entries() -> None:
    signals = list(range(0, 200, 20))  # ten signals, each trade ends by its time stop
    cfg = EngineConfig(time_stop_bars=5, max_trades_per_day=4)
    res = run_backtest(_every(signals), _flat(240), FREE, cfg)  # type: ignore[arg-type]
    assert len(res.trades) == 4 and res.skipped["daily_limit"] == 6

    falling = _flat(240, drift=-0.2)  # every long is stopped out
    cfg = EngineConfig(max_consecutive_losses=2)
    res = run_backtest(_every(signals, stop=1.0), falling, FREE, cfg)  # type: ignore[arg-type]
    assert len(res.trades) == 2 and all(t.pnl < 0 for t in res.trades)

    cfg = EngineConfig(daily_loss_limit_pct=0.9, risk_percent=0.5)
    res = run_backtest(_every(signals, stop=1.0), falling, FREE, cfg)  # type: ignore[arg-type]
    assert len(res.trades) == 2  # two ≈−0.49 % losses (lot rounding) reach −0.9 %


def test_a_bar_confirming_both_sides_stays_ambiguous() -> None:
    """B10: a BUY and two SELL sweeps all confirm on bar 3. The second SELL used to find the
    bar reset to 0 by the first and turn it into a SELL."""
    from app.strategies.sweep_bos import _confirm

    nan = np.nan
    sig_dir, sig_ext = _confirm(
        buy_sweep=np.array([False, False, True, False]),
        sell_sweep=np.array([True, True, False, False]),
        h=np.array([110.0, 110.0, 110.0, 105.0]),
        lo=np.array([90.0, 90.0, 90.0, 95.0]),
        c=np.array([100.0, 105.0, 105.0, 100.0]),
        struct_high=np.array([nan, nan, 99.0, nan]),
        struct_low=np.array([101.0, 101.0, nan, nan]),
        confirm_bars=3,
    )
    assert sig_dir.tolist() == [0, 0, 0, 0] and np.isnan(sig_ext[3])
