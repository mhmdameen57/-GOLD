"""Swing points and market structure (P2-T04), without lookahead.

A swing high at bar i needs `right` later bars to confirm it, so it only becomes known at bar
i + right. `structure()` walks forward and, at every bar, uses only swings confirmed by then:
  - trend  +1 when the last swing high is a higher high AND the last swing low a higher low,
           -1 for lower high AND lower low, 0 otherwise (range)
  - bos    +1 on the bar whose close first breaks above the last confirmed swing high,
           -1 when a close first breaks below the last confirmed swing low (break of structure)
"""

import numpy as np
import pandas as pd

UP, DOWN, RANGE = 1, -1, 0


def swing_points(df: pd.DataFrame, left: int = 2, right: int = 2) -> pd.DataFrame:
    """Fractal pivots (5-bar by default). Values sit on the pivot bar; NaN elsewhere."""
    high, low = df["high"], df["low"]
    left_high = high.shift(1).rolling(left, min_periods=left).max()
    left_low = low.shift(1).rolling(left, min_periods=left).min()
    right_high = high[::-1].shift(1).rolling(right, min_periods=right).max()[::-1]
    right_low = low[::-1].shift(1).rolling(right, min_periods=right).min()[::-1]
    # Strict on the left, inclusive on the right: a flat top yields one pivot, not two.
    is_high = (high > left_high) & (high >= right_high)
    is_low = (low < left_low) & (low <= right_low)
    return pd.DataFrame(
        {"swing_high": high.where(is_high), "swing_low": low.where(is_low)}, index=df.index
    )


def structure(df: pd.DataFrame, left: int = 2, right: int = 2) -> pd.DataFrame:
    """Per-bar causal structure: trend, bos, last confirmed swing high/low prices."""
    swings = swing_points(df, left, right)
    sh = swings["swing_high"].to_numpy()
    sl = swings["swing_low"].to_numpy()
    close = df["close"].to_numpy()
    n = len(df)

    trend = np.zeros(n, dtype=np.int8)
    bos = np.zeros(n, dtype=np.int8)
    last_high = np.full(n, np.nan)
    last_low = np.full(n, np.nan)

    highs: list[float] = []  # confirmed swing highs, oldest first (only the last two matter)
    lows: list[float] = []
    high_broken = low_broken = True
    for t in range(n):
        pivot = t - right  # the pivot confirmed at this bar
        if pivot >= 0:
            if not np.isnan(sh[pivot]):
                highs = [*highs[-1:], float(sh[pivot])]
                high_broken = False
            if not np.isnan(sl[pivot]):
                lows = [*lows[-1:], float(sl[pivot])]
                low_broken = False
        if highs:
            last_high[t] = highs[-1]
            if not high_broken and close[t] > highs[-1]:
                bos[t], high_broken = UP, True
        if lows:
            last_low[t] = lows[-1]
            if not low_broken and close[t] < lows[-1]:
                bos[t], low_broken = DOWN, True
        if len(highs) == 2 and len(lows) == 2:
            hh, hl = highs[1] > highs[0], lows[1] > lows[0]
            lh, ll = highs[1] < highs[0], lows[1] < lows[0]
            trend[t] = UP if (hh and hl) else DOWN if (lh and ll) else RANGE

    return pd.DataFrame(
        {"trend": trend, "bos": bos, "last_swing_high": last_high, "last_swing_low": last_low},
        index=df.index,
    )
