"""Economic calendar (P1-T08) from the public Forex Factory weekly feed.

The feed has title, country (currency code), date (ISO with NY offset), impact, forecast and
previous — it does not publish actual values. Please keep polling polite (every few hours).
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.data.http import get

FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

_IMPACT = {"high": "high", "medium": "medium", "low": "low", "holiday": "holiday"}


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    external_id: str
    time: datetime
    country: str
    title: str
    impact: str
    forecast: str | None
    previous: str | None
    actual: str | None = None


def normalize(item: dict[str, str], source: str = "forexfactory") -> CalendarEvent:
    time = datetime.fromisoformat(item["date"]).astimezone(UTC)
    country = item["country"].upper()
    title = item["title"].strip()
    digest = hashlib.sha1(  # noqa: S324 - identifier, not security
        f"{source}|{country}|{title}|{time.isoformat()}".encode()
    ).hexdigest()
    return CalendarEvent(
        external_id=f"{source}:{digest}",
        time=time,
        country=country,
        title=title,
        impact=_IMPACT.get(item.get("impact", "").strip().lower(), "low"),
        forecast=item.get("forecast") or None,
        previous=item.get("previous") or None,
    )


async def fetch_week(client: httpx.AsyncClient, url: str = FEED_URL) -> list[CalendarEvent]:
    res = await get(client, url)
    return [normalize(item) for item in res.json()]
