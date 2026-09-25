"""Pre-trade filters (P3-T04/05). Each returns a reject code, or None when the signal may pass."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class NewsEvent:
    time: datetime
    country: str
    title: str
    impact: str


def news_filter(
    events: Sequence[NewsEvent], now: datetime, minutes: int, countries: Sequence[str]
) -> tuple[str, NewsEvent] | None:
    """FILTER_NEWS when a high-impact event for `countries` is within ±minutes of now."""
    if minutes <= 0:
        return None
    window = timedelta(minutes=minutes)
    wanted = {c.upper() for c in countries}
    for e in sorted(events, key=lambda e: e.time):
        if e.impact == "high" and e.country.upper() in wanted and abs(e.time - now) <= window:
            return "FILTER_NEWS", e
    return None


def trading_session(at: datetime) -> str:
    """Session of a UTC time: London 07–12, New York 12–21, Asia otherwise (incl. the rollover)."""
    hour = at.hour
    if 7 <= hour < 12:
        return "london"
    if 12 <= hour < 21:
        return "new_york"
    return "asia"


def session_filter(at: datetime, allowed: Sequence[str]) -> str | None:
    """FILTER_SESSION outside the user's trading hours (P4-T19). Empty = no restriction."""
    wanted = {s.strip() for s in allowed if s.strip()}
    return "FILTER_SESSION" if wanted and trading_session(at) not in wanted else None


def spread_filter(current: float | None, typical: float, max_multiple: float) -> str | None:
    """FILTER_SPREAD when the live spread exceeds max_multiple × the typical spread for this hour.
    Unknown spread (no live feed yet) never blocks — the backtest cost model covers it."""
    if current is None or typical <= 0 or max_multiple <= 0:
        return None
    return "FILTER_SPREAD" if current > max_multiple * typical else None
