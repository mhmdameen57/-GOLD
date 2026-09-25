"""Merge candles imported into a side database (e.g. a long Dukascopy import that ran while the
live feed was writing to the main one) into the main database, then rebuild the higher
timeframes around the seam so buckets that span both sources are complete.

Existing rows in the main database win (INSERT OR IGNORE): live/broker data is never replaced.

    uv run --extra mt5 python scripts/merge_history.py .data/history.db
"""

import asyncio
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings
from app.data.importer import rebuild_timeframes
from app.db import dispose_engine, get_sessionmaker

SYMBOL = "XAUUSD"


def main_db_path() -> Path:
    url = get_settings().database_url
    if not url.startswith("sqlite"):
        raise SystemExit("This helper merges SQLite files; use pg_dump/pg_restore for PostgreSQL.")
    return Path(url.split("///", 1)[1])


def merge(side: Path, main: Path) -> tuple[int, datetime | None]:
    con = sqlite3.connect(main, timeout=60)
    try:
        con.execute("ATTACH DATABASE ? AS side", (str(side),))
        seam = con.execute(
            "SELECT MIN(time) FROM candles WHERE symbol = ? AND timeframe = 'M1'", (SYMBOL,)
        ).fetchone()[0]
        before = con.total_changes
        with con:  # one short transaction
            con.execute(
                "INSERT OR IGNORE INTO candles SELECT * FROM side.candles WHERE symbol = ?",
                (SYMBOL,),
            )
        written = con.total_changes - before
        con.execute("DETACH DATABASE side")
    finally:
        con.close()
    return written, datetime.fromisoformat(seam).replace(tzinfo=UTC) if seam else None


async def main(side: Path) -> None:
    main_path = main_db_path()
    written, seam = merge(side, main_path)
    print(f"merged {written:,} candles from {side} into {main_path}")
    if seam:
        # Buckets around the old start mix both sources. H1 is complete on both sides (the side
        # import may be H1-only), so the higher timeframes there are rebuilt from H1.
        counts = await rebuild_timeframes(
            get_sessionmaker(),
            SYMBOL,
            seam - timedelta(days=35),
            seam + timedelta(days=35),
            ("H4", "D1", "W1"),
            base="H1",
        )
        print("rebuilt around", seam.date(), counts)
    await dispose_engine()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    asyncio.run(main(Path(sys.argv[1])))
