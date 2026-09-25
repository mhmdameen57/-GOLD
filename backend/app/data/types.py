from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, get_args

Timeframe = Literal["M1", "M5", "M15", "H1", "H4", "D1", "W1"]
TIMEFRAMES: tuple[Timeframe, ...] = get_args(Timeframe)
DERIVED_TIMEFRAMES: tuple[Timeframe, ...] = TIMEFRAMES[1:]  # built from M1

TF_DELTA: dict[Timeframe, timedelta] = {
    "M1": timedelta(minutes=1),
    "M5": timedelta(minutes=5),
    "M15": timedelta(minutes=15),
    "H1": timedelta(hours=1),
    "H4": timedelta(hours=4),
    "D1": timedelta(days=1),
    "W1": timedelta(weeks=1),
}


@dataclass(frozen=True, slots=True)
class Candle:
    """One OHLCV bar. `time` is the bucket open time, timezone-aware UTC."""

    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def as_utc(value: datetime) -> datetime:
    """Normalise to aware UTC (SQLite returns naive datetimes, which we always store as UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
