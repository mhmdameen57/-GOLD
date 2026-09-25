"""Gold-related headlines from RSS feeds (P1-T09). Sentiment is added later (P6)."""

import calendar
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import feedparser
import httpx

from app.data.http import get

DEFAULT_FEEDS = [
    "https://news.google.com/rss/search?q=%28gold+price%29+OR+XAUUSD+OR+bullion&hl=en-US&gl=US&ceid=US:en",
]
DEFAULT_KEYWORDS = ("gold", "xau", "bullion", "precious metal")


@dataclass(frozen=True, slots=True)
class Headline:
    hash: str
    source: str
    title: str
    url: str
    published_at: datetime


def _normalize_title(title: str) -> str:
    # Google News appends " - Publisher"; strip it so the same story from two feeds dedupes.
    title = re.sub(r"\s+-\s+[^-]{2,60}$", "", title)
    return re.sub(r"\W+", " ", title).strip().lower()


def parse_feed(content: bytes, keywords: tuple[str, ...] = DEFAULT_KEYWORDS) -> list[Headline]:
    feed = feedparser.parse(content)
    out = []
    for entry in feed.entries:
        title = str(entry.get("title", "")).strip()
        if not title or not any(k in title.lower() for k in keywords):
            continue
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        if not parsed:
            continue
        source = entry.get("source", {}).get("title") or feed.feed.get("title", "rss")
        out.append(
            Headline(
                hash=hashlib.sha1(_normalize_title(title).encode()).hexdigest(),  # noqa: S324
                source=str(source),
                title=title,
                url=str(entry.get("link", "")),
                published_at=datetime.fromtimestamp(calendar.timegm(parsed), UTC),
            )
        )
    return out


async def fetch_headlines(
    client: httpx.AsyncClient,
    feeds: list[str] | None = None,
    keywords: tuple[str, ...] = DEFAULT_KEYWORDS,
) -> list[Headline]:
    seen: dict[str, Headline] = {}
    for url in feeds or DEFAULT_FEEDS:
        res = await get(client, url)
        for h in parse_feed(res.content, keywords):
            seen.setdefault(h.hash, h)
    return list(seen.values())
