"""Support/resistance (P2-T03): classic pivots + clustered swing levels."""

from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from app.analysis.structure import swing_points


def pivot_points(high: float, low: float, close: float) -> dict[str, float]:
    """Classic floor pivots from the previous completed period (day or week)."""
    p = (high + low + close) / 3
    return {
        "P": p,
        "R1": 2 * p - low,
        "S1": 2 * p - high,
        "R2": p + (high - low),
        "S2": p - (high - low),
        "R3": high + 2 * (p - low),
        "S3": low - 2 * (high - p),
    }


@dataclass(frozen=True)
class Level:
    price: float
    touches: int
    kind: str  # "support" | "resistance" (relative to the current close)
    first_touch: datetime
    last_touch: datetime


def find_levels(
    df: pd.DataFrame,
    atr_value: float,
    *,
    lookback: int = 500,
    tolerance_atr: float = 0.25,
    left: int = 2,
    right: int = 2,
    max_levels: int = 10,
) -> list[Level]:
    """Cluster confirmed swing highs/lows of the last `lookback` bars into price levels.

    Swings closer than `tolerance_atr` × ATR merge into one level (its mean price); strength is
    the number of touches. Only swings confirmed by the last bar are used (no lookahead).
    """
    window = df.iloc[-lookback:]
    swings = swing_points(window, left, right).iloc[: max(0, len(window) - right)]
    points = pd.concat([swings["swing_high"].dropna(), swings["swing_low"].dropna()]).sort_values()
    if points.empty or atr_value <= 0:
        return []

    tolerance = tolerance_atr * atr_value
    clusters: list[list[tuple[pd.Timestamp, float]]] = []
    for ts, price in points.items():
        if clusters:
            prices = [p for _, p in clusters[-1]]
            if abs(price - sum(prices) / len(prices)) <= tolerance:
                clusters[-1].append((ts, float(price)))
                continue
        clusters.append([(ts, float(price))])

    close = float(df["close"].iloc[-1])
    levels = []
    for cluster in clusters:
        times = [t for t, _ in cluster]
        price = sum(p for _, p in cluster) / len(cluster)
        levels.append(
            Level(
                price=round(price, 3),
                touches=len(cluster),
                kind="support" if price < close else "resistance",
                first_touch=min(times).to_pydatetime(),
                last_touch=max(times).to_pydatetime(),
            )
        )
    levels.sort(key=lambda lv: (lv.touches, lv.last_touch), reverse=True)
    return levels[:max_levels]
