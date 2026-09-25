"""Dukascopy historical candles (free, no account) — the history source for backtests.

File layouts (month is 0-based), LZMA compressed, 24-byte big-endian records: seconds from the
file's start in UTC (u32), open, close, low, high (u32, price × point), volume (f32):
    M1: {BASE}/{SYMBOL}/{YYYY}/{MM0}/{DD}/BID_candles_min_1.bi5   one file per day
    H1: {BASE}/{SYMBOL}/{YYYY}/{MM0}/BID_candles_hour_1.bi5       one file per month
Every period is present; periods with zero volume are the market-closed windows and are dropped
(MetaTrader-style: no ticks, no bar). H1 is ~30× fewer requests than M1, which matters because
the feed throttles: it is the way to import long histories for daily/weekly strategies.
"""

import asyncio
import lzma
import struct
from datetime import UTC, date, datetime, timedelta

import httpx

from app.data.http import get_with_retries
from app.data.sources.base import PriceSource
from app.data.types import Candle, Timeframe

BASE_URL = "https://datafeed.dukascopy.com/datafeed"
RECORD = struct.Struct(">IIIIIf")

# Price multiplier per instrument (XAUUSD quotes have 3 decimals).
POINT: dict[str, int] = {"XAUUSD": 1000}


def parse_bi5(raw: bytes, day: date, point: int) -> list[Candle]:
    """Records are offsets from `day` 00:00 UTC (a daily M1 file, or the 1st of a month for H1)."""
    if not raw:
        return []
    data = lzma.decompress(raw)
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
    out: list[Candle] = []
    for offset, o, c, lo, h, vol in RECORD.iter_unpack(data):
        if vol <= 0:
            continue
        out.append(
            Candle(
                time=midnight + timedelta(seconds=offset),
                open=o / point,
                high=h / point,
                low=lo / point,
                close=c / point,
                volume=round(float(vol), 6),
            )
        )
    return out


def day_url(symbol: str, day: date) -> str:
    return f"{BASE_URL}/{symbol}/{day.year}/{day.month - 1:02d}/{day.day:02d}/BID_candles_min_1.bi5"


def month_url(symbol: str, year: int, month: int) -> str:
    return f"{BASE_URL}/{symbol}/{year}/{month - 1:02d}/BID_candles_hour_1.bi5"


class DukascopySource(PriceSource):
    name = "dukascopy"
    native_timeframes: tuple[Timeframe, ...] = ("M1", "H1")

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        concurrency: int = 3,
        retry_base_delay: float = 2.0,
        retry_attempts: int = 8,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=30, headers={"User-Agent": "gold-platform/0.1"}
        )
        self._semaphore = asyncio.Semaphore(concurrency)
        self._retry_base_delay = retry_base_delay
        # The feed answers 503 when it's busy or rate-limiting: be patient (≈4 min worst case).
        self._retry_attempts = retry_attempts

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch_day(self, symbol: str, day: date) -> list[Candle]:
        point = POINT.get(symbol)
        if point is None:
            raise ValueError(f"Unsupported symbol for Dukascopy: {symbol}")
        async with self._semaphore:
            res = await get_with_retries(
                self._client,
                day_url(symbol, day),
                allow_404=True,
                base_delay=self._retry_base_delay,
                attempts=self._retry_attempts,
            )
        return parse_bi5(res.content, day, point) if res is not None else []

    async def fetch_month(self, symbol: str, year: int, month: int) -> list[Candle]:
        point = POINT.get(symbol)
        if point is None:
            raise ValueError(f"Unsupported symbol for Dukascopy: {symbol}")
        async with self._semaphore:
            res = await get_with_retries(
                self._client,
                month_url(symbol, year, month),
                allow_404=True,
                base_delay=self._retry_base_delay,
                attempts=self._retry_attempts,
            )
        return parse_bi5(res.content, date(year, month, 1), point) if res is not None else []

    async def fetch_history(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        if timeframe not in self.native_timeframes:
            raise ValueError("Dukascopy source provides M1 and H1 only; derive other timeframes")
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if timeframe == "H1":
            months: list[tuple[int, int]] = []
            y, m = start.year, start.month
            while datetime(y, m, 1, tzinfo=UTC) < end:
                months.append((y, m))
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
            per_month = await asyncio.gather(*(self.fetch_month(symbol, *ym) for ym in months))
            return [c for candles in per_month for c in candles if start <= c.time < end]
        days: list[date] = []
        d = start.date()
        while datetime(d.year, d.month, d.day, tzinfo=UTC) < end:
            if d.weekday() != 5:  # Saturday: market closed all day
                days.append(d)
            d += timedelta(days=1)
        per_day = await asyncio.gather(*(self.fetch_day(symbol, day) for day in days))
        return [c for candles in per_day for c in candles if start <= c.time < end]
