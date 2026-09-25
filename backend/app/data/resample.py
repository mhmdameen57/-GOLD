"""Build higher timeframes from M1 candles (P1-T06), with buckets aligned to server time."""

from collections.abc import Iterable

import pandas as pd

from app.data.market_hours import to_server_wall
from app.data.types import Candle, Timeframe

COLUMNS = ["open", "high", "low", "close", "volume"]

_FLOOR: dict[Timeframe, str] = {
    "M1": "1min",
    "M5": "5min",
    "M15": "15min",
    "H1": "1h",
    "H4": "4h",
    "D1": "1D",
}


def candles_to_frame(candles: Iterable[Candle]) -> pd.DataFrame:
    rows = [(c.time, c.open, c.high, c.low, c.close, c.volume) for c in candles]
    df = pd.DataFrame(rows, columns=["time", *COLUMNS])
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df.set_index("time").sort_index()


def frame_to_candles(df: pd.DataFrame) -> list[Candle]:
    return [
        Candle(t.to_pydatetime(), float(o), float(h), float(lo), float(c), float(v))
        for t, o, h, lo, c, v in df[COLUMNS].itertuples(index=True, name=None)
    ]


def bucket_starts(index: pd.DatetimeIndex, timeframe: Timeframe) -> pd.DatetimeIndex:
    """UTC bucket open time for every timestamp in `index`.

    The offset of each timestamp inside its bucket is measured on the server-time wall clock and
    subtracted from the UTC time. This is exact whenever no DST switch falls inside the bucket,
    which is guaranteed during trading hours (switches happen while the market is closed).
    """
    wall = to_server_wall(index)
    if timeframe == "W1":
        day = wall.floor("1D")
        start = day - pd.to_timedelta(wall.dayofweek, unit="D")
    else:
        start = wall.floor(_FLOOR[timeframe])
    return index - (wall - start)


def resample(m1: pd.DataFrame, timeframe: Timeframe) -> pd.DataFrame:
    """Aggregate an M1 frame (UTC index) into `timeframe`. Empty buckets are omitted."""
    if m1.empty:
        return m1.copy()
    if timeframe == "M1":
        return m1.copy()
    keys = bucket_starts(pd.DatetimeIndex(m1.index), timeframe)
    out = m1.groupby(keys).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    out.index.name = "time"
    return out
