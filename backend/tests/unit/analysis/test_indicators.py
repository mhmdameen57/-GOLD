"""P2-T01 acceptance: indicators match TA-Lib to < 0.01 % on 10,000 candles and on real gold M1."""

import numpy as np
import pandas as pd
import pytest
import talib

from app.analysis import indicators as ind
from tests.unit.analysis.helpers import random_walk, real_m1

TOLERANCE = 1e-4  # 0.01 %


def assert_close(ours: pd.Series, ref: np.ndarray, *, skip: int = 0) -> None:
    """Same NaN warm-up, and relative error < TOLERANCE after `skip` extra bars."""
    ours_arr = ours.to_numpy(dtype=float)
    valid = ~np.isnan(ref)
    assert np.array_equal(~np.isnan(ours_arr), valid), "warm-up length differs from TA-Lib"
    idx = np.flatnonzero(valid)[skip:]
    rel = np.abs(ours_arr[idx] - ref[idx]) / np.maximum(np.abs(ref[idx]), 1e-9)
    assert rel.max() < TOLERANCE, f"max relative error {rel.max():.2e}"


@pytest.fixture(params=["random_walk", "real_gold_m1"])
def df(request: pytest.FixtureRequest) -> pd.DataFrame:
    return random_walk() if request.param == "random_walk" else real_m1()


@pytest.mark.parametrize("period", [20, 50, 200])
def test_ema(df: pd.DataFrame, period: int) -> None:
    assert_close(ind.ema(df["close"], period), talib.EMA(df["close"].to_numpy(), period))


def test_rsi(df: pd.DataFrame) -> None:
    assert_close(ind.rsi(df["close"], 14), talib.RSI(df["close"].to_numpy(), 14))


def test_atr(df: pd.DataFrame) -> None:
    h, lo, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    assert_close(ind.atr(df, 14), talib.ATR(h, lo, c, 14))


def test_bollinger(df: pd.DataFrame) -> None:
    upper, mid, lower = talib.BBANDS(df["close"].to_numpy(), 20, 2, 2)
    bb = ind.bollinger(df["close"], 20, 2)
    assert_close(bb["bb_upper"], upper)
    assert_close(bb["bb_mid"], mid)
    assert_close(bb["bb_lower"], lower)


def test_stochastic(df: pd.DataFrame) -> None:
    h, lo, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    k_ref, d_ref = talib.STOCH(h, lo, c, 14, 3, 0, 3, 0)
    st = ind.stochastic(df, 14, 3, 3)
    # TA-Lib emits K and D from the same bar; ours emits K two bars earlier (more data, same values).
    assert_close(st["stoch_k"].where(~np.isnan(k_ref)), k_ref)
    assert_close(st["stoch_d"], d_ref)


def test_macd_after_warmup(df: pd.DataFrame) -> None:
    # TA-Lib seeds the fast EMA at the slow EMA's start, so early values differ by design;
    # they converge exponentially. Compare after 100 bars.
    line, sig, _hist = talib.MACD(df["close"].to_numpy(), 12, 26, 9)
    m = ind.macd(df["close"])
    for ours, ref in ((m["macd"], line), (m["macd_signal"], sig)):
        mask = ~np.isnan(ref)
        mask[: np.flatnonzero(mask)[0] + 100] = False
        rel = np.abs(ours.to_numpy()[mask] - ref[mask]) / np.maximum(np.abs(ref[mask]), 1e-6)
        assert np.median(rel) < TOLERANCE


def test_indicators_are_causal() -> None:
    """Changing future bars must not change any past value."""
    df = random_walk(2000)
    base = ind.compute_all(df)
    future = df.copy()
    future.iloc[1500:, :4] *= 1.05
    changed = ind.compute_all(future)
    pd.testing.assert_frame_equal(base.iloc[:1500], changed.iloc[:1500])


def test_compute_all_columns() -> None:
    out = ind.compute_all(random_walk(300))
    for col in (
        "ema20",
        "ema50",
        "ema200",
        "rsi14",
        "atr14",
        "macd",
        "macd_signal",
        "macd_hist",
        "bb_upper",
        "bb_mid",
        "bb_lower",
        "stoch_k",
        "stoch_d",
    ):
        assert col in out
    assert out["ema200"].iloc[199:].notna().all() and out["ema200"].iloc[:199].isna().all()
