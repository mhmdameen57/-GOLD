"""Scheduled US releases as an extra input frame for strategies that trade around them.

Strategies with `needs_events = True` receive `frames[EVENTS_KEY]`: a DataFrame indexed by release
time (UTC) with a `kind` column (cpi | nfp | fomc). Release schedules are public in advance, so
knowing an event's time never leaks the future; only the price reaction is unknown.
Only the official-source rows (app.data.releases) are used: Forex Factory lists the same
releases under other names and would duplicate them.
"""

from datetime import datetime
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import as_utc
from app.models.market import EconomicEvent

EVENTS_KEY: Any = "EVENTS"  # a frames key alongside the timeframes
OFFICIAL_SOURCES = ("fed", "fred")


async def load_event_frame(session: AsyncSession, start: datetime, end: datetime) -> pd.DataFrame:
    rows = await session.scalars(
        select(EconomicEvent)
        .where(
            EconomicEvent.source.in_(OFFICIAL_SOURCES),
            EconomicEvent.time >= start,
            EconomicEvent.time < end,
        )
        .order_by(EconomicEvent.time)
    )
    items = [(as_utc(r.time), r.external_id.split("-", 1)[0]) for r in rows]
    index = pd.DatetimeIndex([t for t, _ in items], name="time")
    return pd.DataFrame({"kind": [k for _, k in items]}, index=index)
