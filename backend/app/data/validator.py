"""Data quality checks (P1-T04, P1-T06).

    python -m app.data.validator --from 2021-09-01 [--to …] [--out report.json]

Per timeframe: duplicates, OHLC consistency, price spikes (> 10 × ATR14), and for M1–H1 gaps
against the market schedule. Whole trading days with no data at all are classified as market
holidays (not gaps) and excluded from completeness. Derived timeframes (M5…W1) are also compared
with a fresh resample of M1.
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.data.market_hours import NEW_YORK, market_open_mask
from app.data.resample import COLUMNS, resample
from app.data.types import TF_DELTA, TIMEFRAMES, Timeframe

SPIKE_ATR_MULTIPLE = 10
CONSISTENCY_TOLERANCE = 0.0005  # 0.05 %
COMPLETENESS_TARGET = 0.995
GAP_CHECK_TIMEFRAMES: tuple[Timeframe, ...] = ("M1", "M5", "M15", "H1")
HOLIDAY_MIN_HOURS = 20  # a whole weekday session missing ⇒ market holiday


@dataclass
class Gap:
    start: str
    end: str
    missing: int


@dataclass
class TimeframeReport:
    timeframe: str
    candles: int
    expected: int | None = None
    completeness: float | None = None
    passed: bool = True
    duplicates: int = 0
    ohlc_errors: list[str] = field(default_factory=list)
    spikes: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    holidays: list[str] = field(default_factory=list)
    mismatches_vs_m1: list[dict[str, Any]] = field(default_factory=list)


def _iso(ts: pd.Timestamp) -> str:
    return str(ts.isoformat())


def check_ohlc(df: pd.DataFrame, limit: int = 20) -> list[str]:
    bad = (
        df[COLUMNS[:4]].isna().any(axis=1)
        | (df["low"] <= 0)
        | (df["high"] < df[["open", "close"]].max(axis=1))
        | (df["low"] > df[["open", "close"]].min(axis=1))
    )
    return [_iso(t) for t in df.index[bad][:limit]]


def find_spikes(df: pd.DataFrame, limit: int = 20) -> list[dict[str, Any]]:
    prev_close = df["close"].shift(1)
    true_range = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr = true_range.rolling(14).mean().shift(1)
    move = (df["close"] - prev_close).abs()
    mask = move > SPIKE_ATR_MULTIPLE * atr
    return [
        {"time": _iso(t), "move": round(float(move[t]), 3), "atr": round(float(atr[t]), 3)}
        for t in df.index[mask][:limit]
    ]


def find_gaps(
    df: pd.DataFrame, timeframe: Timeframe, start: datetime, end: datetime, limit: int = 50
) -> tuple[int, int, list[Gap], list[str]]:
    """Returns (expected, present, gaps, holidays) for a ≤H1 timeframe over [start, end)."""
    step = TF_DELTA[timeframe]
    grid = pd.date_range(
        pd.Timestamp(start).ceil(step), pd.Timestamp(end), freq=step, inclusive="left"
    )
    grid = grid[market_open_mask(grid)]
    present = grid.isin(df.index)
    missing = grid[~present]

    # Missing time grouped by NY trading date: a full weekday session gone ⇒ holiday.
    holidays: list[str] = []
    holiday_mask = np.zeros(len(grid), dtype=bool)
    if len(missing):
        session_day = (grid.tz_convert(NEW_YORK) + pd.Timedelta(hours=7)).normalize()
        missing_per_day = pd.Series(~present, index=session_day).groupby(level=0).sum()
        slots_per_day = pd.Series(1, index=session_day).groupby(level=0).sum()
        full_hours = HOLIDAY_MIN_HOURS * (pd.Timedelta(hours=1) / step)
        holiday_days = missing_per_day[
            (missing_per_day == slots_per_day) & (slots_per_day >= full_hours)
        ].index
        holidays = [d.strftime("%Y-%m-%d") for d in holiday_days]
        holiday_mask = session_day.isin(holiday_days)

    expected = int((~holiday_mask).sum())
    present_count = int((present & ~holiday_mask).sum())

    gaps: list[Gap] = []
    real_missing = grid[~present & ~holiday_mask]
    if len(real_missing):
        # Consecutive missing slots (in grid order) form one gap.
        positions = np.flatnonzero(~present & ~holiday_mask)
        breaks = np.flatnonzero(np.diff(positions) != 1) + 1
        for run in np.split(positions, breaks):
            gaps.append(Gap(_iso(grid[run[0]]), _iso(grid[run[-1]] + step), len(run)))
        gaps.sort(key=lambda g: g.missing, reverse=True)
    return expected, present_count, gaps[:limit], holidays


def compare_with_m1(
    stored: pd.DataFrame, m1: pd.DataFrame, timeframe: Timeframe, limit: int = 20
) -> list[dict[str, Any]]:
    fresh = resample(m1, timeframe)
    common = stored.index.intersection(fresh.index)
    if common.empty:
        return []
    a = stored.loc[common, COLUMNS[:4]]
    b = fresh.loc[common, COLUMNS[:4]]
    rel = ((a - b).abs() / b).max(axis=1)
    bad = rel[rel > CONSISTENCY_TOLERANCE]
    return [{"time": _iso(t), "max_rel_diff": round(float(v), 6)} for t, v in bad[:limit].items()]


def validate_frames(
    frames: dict[Timeframe, pd.DataFrame], start: datetime, end: datetime
) -> list[TimeframeReport]:
    reports = []
    m1 = frames.get("M1")
    for tf in TIMEFRAMES:
        df = frames.get(tf)
        if df is None:
            continue
        rep = TimeframeReport(
            timeframe=tf,
            candles=len(df),
            duplicates=int(df.index.duplicated().sum()),
            ohlc_errors=check_ohlc(df),
            spikes=find_spikes(df),
        )
        if tf in GAP_CHECK_TIMEFRAMES:
            expected, present, gaps, holidays = find_gaps(df, tf, start, end)
            rep.expected = expected
            rep.completeness = round(present / expected, 5) if expected else None
            rep.gaps, rep.holidays = gaps, holidays
        if tf != "M1" and m1 is not None:
            rep.mismatches_vs_m1 = compare_with_m1(df, m1, tf)
        rep.passed = (
            rep.duplicates == 0
            and not rep.ohlc_errors
            and not rep.mismatches_vs_m1
            and (rep.completeness is None or rep.completeness >= COMPLETENESS_TARGET)
        )
        reports.append(rep)
    return reports


async def _main(argv: list[str]) -> int:
    from app.data.repository import load_candles
    from app.data.resample import candles_to_frame
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.data.validator")
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", default=None)
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--out", default=None, help="write the JSON report here")
    args = parser.parse_args(argv)
    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else datetime.now(UTC)

    frames: dict[Timeframe, pd.DataFrame] = {}
    async with get_sessionmaker()() as s:
        for tf in TIMEFRAMES:
            candles = await load_candles(s, args.symbol, tf, start, end)
            if candles:
                frames[tf] = candles_to_frame(candles)
    await dispose_engine()

    reports = validate_frames(frames, start, end)
    payload = {
        "symbol": args.symbol,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "timeframes": [asdict(r) for r in reports],
    }
    text = json.dumps(payload, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")  # noqa: ASYNC240 - CLI, runs once
    for r in reports:
        comp = f"{r.completeness:.3%}" if r.completeness is not None else "  n/a  "
        print(
            f"{'PASS' if r.passed else 'FAIL'}  {r.timeframe:>3}  {r.candles:>9,} candles  "
            f"completeness {comp}  gaps {len(r.gaps)}  holidays {len(r.holidays)}  "
            f"spikes {len(r.spikes)}  mismatches {len(r.mismatches_vs_m1)}"
        )
    return 0 if all(r.passed for r in reports) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
