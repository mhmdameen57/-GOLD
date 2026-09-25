"""Sync jobs that persist macro series, calendar events and headlines. Scheduled by Celery beat."""

from datetime import date, timedelta

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.data.repository import dialect_insert
from app.data.sources.calendar import fetch_week
from app.data.sources.fred import SERIES, FredClient
from app.data.sources.news import fetch_headlines
from app.models.market import EconomicEvent, MacroSeries, NewsItem

log = structlog.get_logger()

# FRED revises recent observations; re-read this many days on every sync.
FRED_REVISION_WINDOW = timedelta(days=30)
FRED_HISTORY_START = date(2019, 1, 1)


async def sync_fred(
    sessions: async_sessionmaker[AsyncSession], client: FredClient
) -> dict[str, int]:
    counts = {}
    for series_id in SERIES:
        async with sessions() as s:
            last = await s.scalar(
                select(func.max(MacroSeries.date)).where(MacroSeries.series_id == series_id)
            )
            start = (last - FRED_REVISION_WINDOW) if last else FRED_HISTORY_START
            observations = await client.observations(series_id, start)
            if observations:
                stmt = dialect_insert(s, MacroSeries).values(
                    [{"series_id": series_id, "date": d, "value": v} for d, v in observations]
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["series_id", "date"], set_={"value": stmt.excluded.value}
                )
                await s.execute(stmt)
                await s.commit()
            counts[series_id] = len(observations)
    log.info("fred_synced", **counts)
    return counts


async def sync_calendar(
    sessions: async_sessionmaker[AsyncSession], client: httpx.AsyncClient
) -> int:
    # The feed can list the same event twice; one statement may not upsert a key twice.
    events = list({e.external_id: e for e in await fetch_week(client)}.values())
    if not events:
        return 0
    async with sessions() as s:
        stmt = dialect_insert(s, EconomicEvent).values(
            [
                {
                    "source": "forexfactory",
                    "external_id": e.external_id,
                    "time": e.time,
                    "country": e.country,
                    "title": e.title,
                    "impact": e.impact,
                    "forecast": e.forecast,
                    "previous": e.previous,
                    "actual": e.actual,
                }
                for e in events
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["external_id"],
            set_={k: stmt.excluded[k] for k in ("impact", "forecast", "previous", "actual")}
            | {"updated_at": func.now()},
        )
        await s.execute(stmt)
        await s.commit()
    log.info("calendar_synced", events=len(events))
    return len(events)


async def sync_news(
    sessions: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    feeds: list[str] | None = None,
) -> int:
    """Store new headlines; returns how many were new."""
    headlines = await fetch_headlines(client, feeds)
    if not headlines:
        return 0
    async with sessions() as s:
        before = await s.scalar(select(func.count()).select_from(NewsItem)) or 0
        stmt = (
            dialect_insert(s, NewsItem)
            .values(
                [
                    {
                        "hash": h.hash,
                        "source": h.source,
                        "title": h.title,
                        "url": h.url,
                        "published_at": h.published_at,
                    }
                    for h in headlines
                ]
            )
            .on_conflict_do_nothing(index_elements=["hash"])
        )
        await s.execute(stmt)
        await s.commit()
        after = await s.scalar(select(func.count()).select_from(NewsItem)) or 0
    log.info("news_synced", fetched=len(headlines), new=after - before)
    return after - before


async def sync_releases(
    sessions: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    fred_api_key: str,
    since: date,
) -> dict[str, int]:
    """Past US releases (FOMC always; CPI and jobs report when a FRED key is set) → events.

    Stored with source "fed"/"fred" and impact "high", so the news filter sees them too; the
    news strategy reads only these sources (Forex Factory lists the same events differently)."""
    from app.data.sources.release_calendar import (
        FRED_RELEASES,
        Release,
        fetch_fomc,
        fetch_fred_releases,
    )

    releases: list[Release] = await fetch_fomc(client, since)
    counts = {"fomc": len(releases)}
    if fred_api_key:
        for kind in FRED_RELEASES:
            found = await fetch_fred_releases(client, fred_api_key, kind, since)
            releases += found
            counts[kind] = len(found)
    if releases:
        async with sessions() as s:
            stmt = dialect_insert(s, EconomicEvent).values(
                [
                    {
                        "source": "fed" if r.kind == "fomc" else "fred",
                        "external_id": r.external_id,
                        "time": r.time,
                        "country": "USD",
                        "title": r.title,
                        "impact": "high",
                    }
                    for r in releases
                ]
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["external_id"],
                set_={"time": stmt.excluded.time, "title": stmt.excluded.title},
            )
            await s.execute(stmt)
            await s.commit()
    log.info("releases_synced", **counts)
    return counts
