"""Candle persistence. Upserts use the dialect's ON CONFLICT (PostgreSQL in production,
SQLite in unit tests)."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import Candle, Timeframe, as_utc
from app.models.market import CandleRow

# PostgreSQL allows 65,535 bind parameters per statement; 8 columns × 4000 rows stays well below.
BATCH = 4000


def dialect_insert(session: AsyncSession, model: type) -> Any:
    """INSERT supporting on_conflict_* (PostgreSQL in production, SQLite in unit tests)."""
    dialect = session.get_bind().dialect.name
    return (postgresql if dialect == "postgresql" else sqlite).insert(model)


async def upsert_candles(
    session: AsyncSession,
    symbol: str,
    timeframe: Timeframe,
    candles: Sequence[Candle],
    *,
    update: bool = False,
) -> int:
    """Insert candles; existing (symbol, timeframe, time) rows are kept, or overwritten if `update`.

    `update=True` is for derived timeframes, whose last bucket grows as more M1 data arrives.
    """
    for i in range(0, len(candles), BATCH):
        rows = [
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "time": c.time,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in candles[i : i + BATCH]
        ]
        stmt = dialect_insert(session, CandleRow).values(rows)
        keys = ["symbol", "timeframe", "time"]
        if update:
            stmt = stmt.on_conflict_do_update(
                index_elements=keys,
                set_={k: stmt.excluded[k] for k in ("open", "high", "low", "close", "volume")},
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=keys)
        await session.execute(stmt)
    return len(candles)


async def last_candle_time(
    session: AsyncSession, symbol: str, timeframe: Timeframe
) -> datetime | None:
    value = await session.scalar(
        select(func.max(CandleRow.time)).where(
            CandleRow.symbol == symbol, CandleRow.timeframe == timeframe
        )
    )
    return as_utc(value) if value is not None else None


def _to_candle(row: CandleRow) -> Candle:
    return Candle(as_utc(row.time), row.open, row.high, row.low, row.close, row.volume)


async def load_candles(
    session: AsyncSession, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
) -> list[Candle]:
    """Candles with start <= time < end, oldest first."""
    rows = await session.scalars(
        select(CandleRow)
        .where(
            CandleRow.symbol == symbol,
            CandleRow.timeframe == timeframe,
            CandleRow.time >= start,
            CandleRow.time < end,
        )
        .order_by(CandleRow.time)
    )
    return [_to_candle(r) for r in rows]


async def latest_candles(
    session: AsyncSession,
    symbol: str,
    timeframe: Timeframe,
    *,
    to: datetime | None = None,
    start: datetime | None = None,
    limit: int = 500,
) -> list[Candle]:
    """The newest `limit` candles with time <= `to` (and >= `start`), returned oldest first."""
    stmt = select(CandleRow).where(CandleRow.symbol == symbol, CandleRow.timeframe == timeframe)
    if to is not None:
        stmt = stmt.where(CandleRow.time <= to)
    if start is not None:
        stmt = stmt.where(CandleRow.time >= start)
    rows = await session.scalars(stmt.order_by(CandleRow.time.desc()).limit(limit))
    return [_to_candle(r) for r in rows][::-1]
