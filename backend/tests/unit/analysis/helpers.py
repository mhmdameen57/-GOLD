from datetime import date

import numpy as np
import pandas as pd

from app.data.resample import candles_to_frame
from tests.unit.data.helpers import dukascopy_day


def random_walk(
    n: int = 10_000, seed: int = 7, start: float = 2000.0, freq: str = "1h"
) -> pd.DataFrame:
    """Reproducible OHLCV random walk with realistic-ish wicks."""
    rng = np.random.default_rng(seed)
    close = start + np.cumsum(rng.normal(0, 2.0, n))
    open_ = np.concatenate([[start], close[:-1]])
    wick = np.abs(rng.normal(0, 1.2, (2, n)))
    high = np.maximum(open_, close) + wick[0]
    low = np.minimum(open_, close) - wick[1]
    idx = pd.date_range("2022-01-03", periods=n, freq=freq, tz="UTC", name="time")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": rng.uniform(1, 10, n)},
        index=idx,
    )


def real_m1() -> pd.DataFrame:
    return candles_to_frame(
        [
            c
            for d in (date(2024, 1, 3), date(2024, 1, 5), date(2024, 1, 7))
            for c in dukascopy_day(d)
        ]
    )
