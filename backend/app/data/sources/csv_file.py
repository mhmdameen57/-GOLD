"""Import candles from CSV files: MetaTrader 5 exports ("Export bars") or a generic ISO-time CSV.

MT5 exports are tab-separated with a header like
    <DATE> <TIME> <OPEN> <HIGH> <LOW> <CLOSE> <TICKVOL> <VOL> <SPREAD>
and times in the broker's server time. `timezone` selects how to read them:
    "server"  – the common NY+7 convention (UTC+2 winter / UTC+3 summer), DST-aware
    "UTC"     – already UTC
    "+3" etc. – fixed offset in hours
"""

import csv
import io
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from app.data.market_hours import server_wall_to_utc
from app.data.sources.base import PriceSource
from app.data.types import Candle, Timeframe


def _to_utc(naive: datetime, tz: str) -> datetime:
    if tz == "server":
        return server_wall_to_utc(naive)
    if tz.upper() == "UTC":
        return naive.replace(tzinfo=UTC)
    return naive.replace(tzinfo=timezone(timedelta(hours=float(tz)))).astimezone(UTC)


def parse_mt5_csv(text: str, tz: str = "server") -> list[Candle]:
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    header = [h.strip("<>").upper() for h in next(reader)]
    col = {name: i for i, name in enumerate(header)}
    has_time = "TIME" in col
    out = []
    for row in reader:
        if not row:
            continue
        stamp = row[col["DATE"]] + (" " + row[col["TIME"]] if has_time else " 00:00:00")
        naive = datetime.strptime(stamp, "%Y.%m.%d %H:%M:%S")
        volume_col = "TICKVOL" if "TICKVOL" in col else "VOL"
        out.append(
            Candle(
                time=_to_utc(naive, tz),
                open=float(row[col["OPEN"]]),
                high=float(row[col["HIGH"]]),
                low=float(row[col["LOW"]]),
                close=float(row[col["CLOSE"]]),
                volume=float(row[col[volume_col]]) if volume_col in col else 0.0,
            )
        )
    return sorted(out, key=lambda c: c.time)


def parse_generic_csv(text: str) -> list[Candle]:
    """Header time,open,high,low,close[,volume]; time is ISO 8601 or UNIX seconds."""
    reader = csv.DictReader(io.StringIO(text))
    out = []
    for row in reader:
        raw = row["time"].strip()
        t = (
            datetime.fromtimestamp(int(raw), UTC)
            if raw.isdigit()
            else datetime.fromisoformat(raw.replace("Z", "+00:00"))
        )
        if t.tzinfo is None:
            t = t.replace(tzinfo=UTC)
        out.append(
            Candle(
                time=t.astimezone(UTC),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0),
            )
        )
    return sorted(out, key=lambda c: c.time)


def parse_csv(text: str, tz: str = "server") -> list[Candle]:
    first_line = text.lstrip("﻿").split("\n", 1)[0]
    if first_line.startswith("<DATE>"):
        return parse_mt5_csv(text.lstrip("﻿"), tz)
    return parse_generic_csv(text.lstrip("﻿"))


class CsvSource(PriceSource):
    """A single-timeframe CSV file exposed as a PriceSource for the importer."""

    name = "csv"

    def __init__(self, path: Path, timeframe: Timeframe, tz: str = "server") -> None:
        self.path = path
        self.native_timeframes = (timeframe,)
        self._candles = parse_csv(path.read_text(encoding="utf-8-sig"), tz)

    async def fetch_history(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        if timeframe not in self.native_timeframes:
            raise ValueError(f"{self.path.name} contains {self.native_timeframes[0]} only")
        return [c for c in self._candles if start <= c.time < end]
