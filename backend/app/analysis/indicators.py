"""Technical indicators (P2-T01) — pure, causal functions on pandas objects.

Definitions follow TA-Lib (verified in tests to < 0.01 %): EMA and Wilder smoothing are seeded
with a simple average of the first `period` values; Bollinger uses the population std-dev;
Stochastic uses SMA smoothing. Every value at row i depends only on rows <= i.
"""

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def _seeded_ewm(series: pd.Series, period: int, alpha: float) -> pd.Series:
    """Recursive smoothing seeded with the SMA of the first `period` valid values."""
    values = series.astype(float)
    first = values.first_valid_index()
    if first is None:
        return values * np.nan
    start = values.index.get_loc(first)
    seed_pos = start + period - 1
    if seed_pos >= len(values):
        return values * np.nan
    seeded = values.copy()
    seeded.iloc[:seed_pos] = np.nan
    seeded.iloc[seed_pos] = values.iloc[start : seed_pos + 1].mean()
    return (
        seeded.ewm(alpha=alpha, adjust=False, ignore_na=True)
        .mean()
        .where(np.arange(len(values)) >= seed_pos)
    )


def ema(series: pd.Series, period: int) -> pd.Series:
    return _seeded_ewm(series, period, 2 / (period + 1))


def wilder(series: pd.Series, period: int) -> pd.Series:
    """Wilder's smoothing (RMA), used by RSI and ATR."""
    return _seeded_ewm(series, period, 1 / period)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = wilder(delta.clip(lower=0), period)
    loss = wilder((-delta).clip(lower=0), period)
    rs = gain / loss
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0).where(gain.notna())


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.where(prev_close.notna())  # TA-Lib starts TR at the second bar


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return wilder(true_range(df), period)


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal)
    return pd.DataFrame({"macd": line, "macd_signal": sig, "macd_hist": line - sig})


def bollinger(close: pd.Series, period: int = 20, k: float = 2.0) -> pd.DataFrame:
    mid = sma(close, period)
    std = close.rolling(period, min_periods=period).std(ddof=0)
    return pd.DataFrame({"bb_mid": mid, "bb_upper": mid + k * std, "bb_lower": mid - k * std})


def stochastic(
    df: pd.DataFrame, k_period: int = 14, k_smooth: int = 3, d_period: int = 3
) -> pd.DataFrame:
    lowest = df["low"].rolling(k_period, min_periods=k_period).min()
    highest = df["high"].rolling(k_period, min_periods=k_period).max()
    span = (highest - lowest).replace(0, np.nan)
    fast_k = 100 * (df["close"] - lowest) / span
    slow_k = sma(fast_k, k_smooth)
    return pd.DataFrame({"stoch_k": slow_k, "stoch_d": sma(slow_k, d_period)})


def compute_all(df: pd.DataFrame) -> pd.DataFrame:
    """The standard indicator set (FR-ANL-01) as extra columns on a copy of an OHLCV frame."""
    out = df.copy()
    close = out["close"]
    for period in (20, 50, 200):
        out[f"ema{period}"] = ema(close, period)
    out["rsi14"] = rsi(close, 14)
    out["atr14"] = atr(out, 14)
    out = out.join(macd(close)).join(bollinger(close)).join(stochastic(out))
    return out
