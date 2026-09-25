from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from app.data.sources.dukascopy import POINT, parse_bi5
from app.data.types import Candle

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def dukascopy_day(day: date) -> list[Candle]:
    """Real Dukascopy M1 data for 2024-01-03 (Wed), 01-05 (Fri), 01-06 (Sat), 01-07 (Sun)."""
    raw = (
        FIXTURES / "dukascopy" / f"XAUUSD-{day.year}-{day.month - 1:02d}-{day.day:02d}.bi5"
    ).read_bytes()
    return parse_bi5(raw, day, POINT["XAUUSD"])


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[misc]


def synthetic_m1(start: datetime, minutes: int, price: float = 2000.0) -> list[Candle]:
    """Flat-ish M1 series every minute from `start` (ignores market hours)."""
    out = []
    for i in range(minutes):
        p = price + (i % 7) * 0.1
        out.append(Candle(start + timedelta(minutes=i), p, p + 0.3, p - 0.2, p + 0.1, 1.0))
    return out
