"""Historical import (P1-T03).

    python -m app.data.importer dukascopy --from 2021-09-01 [--to 2026-09-24]
    python -m app.data.importer csv --file export.csv --tf M1 [--tz server|UTC|+3]

M1 is imported first (resumable: continues after the last stored M1 candle, idempotent upserts),
then every higher timeframe is rebuilt from M1 in week-aligned chunks so no bucket is split.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.data.http import FetchError
from app.data.market_hours import week_start_utc
from app.data.repository import last_candle_time, load_candles, upsert_candles
from app.data.resample import bucket_starts, candles_to_frame, frame_to_candles, resample
from app.data.sources.base import PriceSource
from app.data.types import DERIVED_TIMEFRAMES, TIMEFRAMES, Candle, Timeframe

log = structlog.get_logger()

Progress = Callable[[datetime, int], None]


async def import_candles(
    sessions: async_sessionmaker[AsyncSession],
    source: PriceSource,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    *,
    chunk: timedelta = timedelta(days=14),
    resume: bool = True,
    on_progress: Progress | None = None,
    chunk_retries: int = 3,
    cooldown: float = 120.0,
) -> int:
    """Fetch [start, end) from `source` in chunks and store it. Returns candles written."""
    if resume:
        async with sessions() as s:
            last = await last_candle_time(s, symbol, timeframe)
        if last is not None and last >= start:
            start = last + timedelta(minutes=1)
    total = 0
    cursor = start
    while cursor < end:
        upper = min(cursor + chunk, end)
        candles = await _fetch_chunk(
            source, symbol, timeframe, cursor, upper, chunk_retries, cooldown
        )
        async with sessions() as s:
            total += await upsert_candles(s, symbol, timeframe, candles)
            await s.commit()
        log.info(
            "import_chunk",
            source=source.name,
            tf=timeframe,
            start=cursor.isoformat(),
            n=len(candles),
        )
        if on_progress:
            on_progress(upper, total)
        cursor = upper
    return total


async def _fetch_chunk(
    source: PriceSource,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    retries: int,
    cooldown: float,
) -> list[Candle]:
    """A chunk that still fails after per-request retries gets a cool-down and another try."""
    for attempt in range(retries + 1):
        try:
            return await source.fetch_history(symbol, timeframe, start, end)
        except FetchError as exc:
            if attempt == retries:
                raise
            log.warning("chunk_cooldown", start=start.isoformat(), error=str(exc), wait=cooldown)
            await asyncio.sleep(cooldown)
    raise AssertionError("unreachable")  # pragma: no cover


async def rebuild_timeframes(
    sessions: async_sessionmaker[AsyncSession],
    symbol: str,
    start: datetime,
    end: datetime,
    timeframes: tuple[Timeframe, ...] = DERIVED_TIMEFRAMES,
    *,
    weeks_per_chunk: int = 4,
    base: Timeframe = "M1",
) -> dict[str, int]:
    """Recompute `timeframes` from stored `base` candles for [start, end), overwriting buckets.

    Only complete buckets are written (E11): the one that contains `end` is still forming, and a
    stored partial H1 or H4 would be read as closed by charts and backtests until the live
    builder closes it, while that builder continues it from the stored M1 anyway (resume)."""
    counts: dict[str, int] = dict.fromkeys(timeframes, 0)
    forming = {tf: complete_before(end, tf) for tf in timeframes}
    cursor = week_start_utc(start)
    while cursor < end:
        upper = week_start_utc(cursor + timedelta(weeks=weeks_per_chunk, days=1))
        async with sessions() as s:
            m1 = await load_candles(s, symbol, base, cursor, min(upper, end))
            if m1:
                frame = candles_to_frame(m1)
                for tf in timeframes:
                    done = resample(frame, tf)
                    done = done[done.index < forming[tf]]
                    counts[tf] += await upsert_candles(
                        s, symbol, tf, frame_to_candles(done), update=True
                    )
                await s.commit()
        cursor = upper
    return counts


def complete_before(end: datetime, tf: Timeframe) -> pd.Timestamp:
    """Start of the `tf` bucket that contains `end`: every bucket before it is complete."""
    return bucket_starts(pd.DatetimeIndex([pd.Timestamp(end)]), tf)[0]


def _parse_date(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


async def _main(argv: list[str]) -> int:
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.data.importer")
    sub = parser.add_subparsers(dest="source", required=True)
    duka = sub.add_parser("dukascopy", help="free M1/H1 history (no account needed)")
    duka.add_argument("--from", dest="start", type=_parse_date, required=True)
    duka.add_argument("--to", dest="end", type=_parse_date, default=datetime.now(UTC))
    duka.add_argument("--concurrency", type=int, default=3)
    duka.add_argument(
        "--tf",
        choices=["M1", "H1"],
        default="M1",
        help="H1 = one request per month: fast long histories for H4/D1/W1 strategies",
    )
    csvp = sub.add_parser("csv", help="MetaTrader 5 export or generic CSV")
    csvp.add_argument("--file", type=Path, required=True)
    csvp.add_argument("--tf", choices=TIMEFRAMES, default="M1")
    csvp.add_argument("--tz", default="server", help="server | UTC | fixed offset like +3")
    parser.add_argument("--symbol", default="XAUUSD")
    args = parser.parse_args(argv)

    sessions = get_sessionmaker()
    source: PriceSource
    tf: Timeframe
    if args.source == "dukascopy":
        from app.data.sources.dukascopy import DukascopySource

        source = DukascopySource(concurrency=args.concurrency)
        start, end, tf = args.start, args.end, args.tf
    else:
        from app.data.sources.csv_file import CsvSource

        source = CsvSource(args.file, args.tf, args.tz)
        candles = await source.fetch_history(
            args.symbol, args.tf, datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)
        )
        if not candles:
            print("No candles found in file", file=sys.stderr)
            return 1
        start, end, tf = candles[0].time, candles[-1].time + timedelta(seconds=1), args.tf

    def progress(upto: datetime, n: int) -> None:
        done = (upto - start) / (end - start) if end > start else 1
        print(f"\r{done:6.1%}  up to {upto:%Y-%m-%d}  {n:,} candles", end="", flush=True)

    # Monthly H1 files: a year per chunk (12 requests) instead of re-reading a month per chunk.
    chunk = timedelta(days=366) if tf == "H1" else timedelta(days=14)
    written = await import_candles(
        sessions, source, args.symbol, tf, start, end, chunk=chunk, on_progress=progress
    )
    print(f"\nImported {written:,} {tf} candles")
    if tf in ("M1", "H1"):
        derived: tuple[Timeframe, ...] = DERIVED_TIMEFRAMES if tf == "M1" else ("H4", "D1", "W1")
        counts = await rebuild_timeframes(sessions, args.symbol, start, end, derived, base=tf)
        print("Rebuilt:", ", ".join(f"{k}={v:,}" for k, v in counts.items()))
    await dispose_engine()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
