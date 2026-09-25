"""Load historical US release dates into economic_events (FOMC always; CPI/NFP need FRED_API_KEY).

python -m app.data.releases --since 2021-01-01
"""

import argparse
import asyncio
import sys
from datetime import date

import httpx


async def _main(argv: list[str]) -> int:
    from app.config import get_settings
    from app.data.jobs import sync_releases
    from app.data.sources.release_calendar import BROWSER_UA
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.data.releases")
    parser.add_argument("--since", type=date.fromisoformat, default=date(2021, 1, 1))
    args = parser.parse_args(argv)
    key = get_settings().fred_api_key
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": BROWSER_UA}) as client:
        counts = await sync_releases(get_sessionmaker(), client, key, args.since)
    await dispose_engine()
    print("loaded:", ", ".join(f"{k}={v}" for k, v in counts.items()))
    if not key:
        print("CPI and jobs-report dates need FRED_API_KEY in backend/.env (free).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
