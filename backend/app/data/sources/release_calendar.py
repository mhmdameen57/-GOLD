"""Historical US release dates from official sources (news research, docs/research).

The Forex Factory feed only covers the current week. For backtests we need every past release:
    FOMC statements  federalreserve.gov meeting calendar ("Statement:" of each meeting), 14:00 ET
    CPI              FRED release dates, release_id 10 ("Consumer Price Index"),       08:30 ET
    Jobs report      FRED release dates, release_id 50 ("Employment Situation"),      08:30 ET
FRED needs a free API key (FRED_API_KEY). Times are converted from New York time, so they
follow US daylight saving (12:30 UTC in summer, 13:30 in winter for the 08:30 releases).
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import httpx

from app.data.http import get

NEW_YORK = ZoneInfo("America/New_York")
FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FRED_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
)

# kind → (FRED release id, New York release time, title)
FRED_RELEASES: dict[str, tuple[int, time, str]] = {
    "cpi": (10, time(8, 30), "US CPI"),
    "nfp": (50, time(8, 30), "US Employment Situation (NFP)"),
}
FOMC_TIME = time(14, 0)

# A meeting statement is the link in the block labelled "Statement:" (other links on the page —
# "Statement on Longer-Run Goals", notation votes, minutes — are not rate decisions).
_STATEMENT = re.compile(r"<strong>Statement:</strong>(?:(?!</div>).)*?monetary(\d{8})a", re.S)


@dataclass(frozen=True)
class Release:
    kind: str  # cpi | nfp | fomc
    time: datetime  # aware UTC
    title: str

    @property
    def external_id(self) -> str:
        return f"{self.kind}-{self.time.date().isoformat()}"


def ny_to_utc(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=NEW_YORK).astimezone(UTC)


def parse_fomc_statements(html: str) -> list[date]:
    days = {datetime.strptime(d, "%Y%m%d").date() for d in _STATEMENT.findall(html)}
    return sorted(days)


async def fetch_fomc(client: httpx.AsyncClient, since: date) -> list[Release]:
    res = await get(client, FOMC_URL)  # the client must send BROWSER_UA (the Fed blocks bots)
    return [
        Release("fomc", ny_to_utc(d, FOMC_TIME), "FOMC Statement")
        for d in parse_fomc_statements(res.text)
        if d >= since
    ]


async def fetch_fred_releases(
    client: httpx.AsyncClient, api_key: str, kind: str, since: date
) -> list[Release]:
    if not api_key:
        raise ValueError("FRED_API_KEY is not set")
    release_id, at, title = FRED_RELEASES[kind]
    res = await get(
        client,
        FRED_RELEASE_DATES_URL,
        params={
            "release_id": str(release_id),
            "api_key": api_key,
            "file_type": "json",
            "realtime_start": since.isoformat(),
            "include_release_dates_with_no_data": "false",
            "sort_order": "asc",
            "limit": "10000",
        },
    )
    days = sorted({date.fromisoformat(r["date"]) for r in res.json().get("release_dates", [])})
    if kind == "cpi":
        # FRED also dates the February seasonal-factor revision (a few days before that month's
        # CPI). It moves nothing: keep one release per month, the last one.
        by_month = {(d.year, d.month): d for d in days}
        days = sorted(by_month.values())
    today = datetime.now(UTC).date()
    return [Release(kind, ny_to_utc(d, at), title) for d in days if since <= d <= today]
