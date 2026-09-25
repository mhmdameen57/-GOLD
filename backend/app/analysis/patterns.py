"""Candlestick patterns (P2-T05) as boolean Series. Thresholds are parameters."""

import pandas as pd


def _parts(df: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    body = (df["close"] - df["open"]).abs()
    rng = df["high"] - df["low"]
    upper = df["high"] - df[["open", "close"]].max(axis=1)
    lower = df[["open", "close"]].min(axis=1) - df["low"]
    return body, rng, upper, lower


def bullish_engulfing(df: pd.DataFrame, min_body_ratio: float = 0.3) -> pd.Series:
    """Bearish candle followed by a bullish one whose body covers the previous body."""
    o, c = df["open"], df["close"]
    body, rng, _, _ = _parts(df)
    prev_bear = c.shift(1) < o.shift(1)
    return (
        prev_bear
        & (c > o)
        & (o <= c.shift(1))
        & (c >= o.shift(1))
        & (body > body.shift(1))
        & (body >= min_body_ratio * rng)
    )


def bearish_engulfing(df: pd.DataFrame, min_body_ratio: float = 0.3) -> pd.Series:
    o, c = df["open"], df["close"]
    body, rng, _, _ = _parts(df)
    prev_bull = c.shift(1) > o.shift(1)
    return (
        prev_bull
        & (c < o)
        & (o >= c.shift(1))
        & (c <= o.shift(1))
        & (body > body.shift(1))
        & (body >= min_body_ratio * rng)
    )


def hammer(df: pd.DataFrame, wick_ratio: float = 2.0, max_upper: float = 0.25) -> pd.Series:
    """Long lower wick (≥ wick_ratio × body), small upper wick, body in the top part."""
    body, rng, upper, lower = _parts(df)
    return (rng > 0) & (lower >= wick_ratio * body) & (upper <= max_upper * rng) & (body > 0)


def shooting_star(df: pd.DataFrame, wick_ratio: float = 2.0, max_lower: float = 0.25) -> pd.Series:
    body, rng, upper, lower = _parts(df)
    return (rng > 0) & (upper >= wick_ratio * body) & (lower <= max_lower * rng) & (body > 0)


def doji(df: pd.DataFrame, max_body: float = 0.1) -> pd.Series:
    body, rng, _, _ = _parts(df)
    return (rng > 0) & (body <= max_body * rng)
