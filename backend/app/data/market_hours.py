"""Gold (XAU/USD) trading hours and the "server time" convention used for candle buckets.

Spot gold trades Sunday 18:00 → Friday 17:00 New York time, with a daily break 17:00–18:00 NY.
(Verified against Dukascopy M1 data: zero-volume minutes fall exactly in these windows.)

Candle buckets of H4 and above follow the convention of most MetaTrader brokers: "server time" =
New York wall-clock + 7h (UTC+2 in winter, UTC+3 in summer). A trading day therefore starts at
17:00 NY, so D1 candles contain exactly one session and there is no stub Sunday candle.
DST switches happen at 02:00 NY on Sundays, while the market is closed, so bucket arithmetic never
straddles a transition during trading.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NEW_YORK = ZoneInfo("America/New_York")
SERVER_OFFSET = timedelta(hours=7)

# Monday=0 … Sunday=6
_SATURDAY, _SUNDAY, _FRIDAY = 5, 6, 4
_OPEN_HOUR = 18  # NY
_CLOSE_HOUR = 17  # NY


def session_hours(index: pd.DatetimeIndex, zone: str) -> "np.ndarray[Any, Any]":
    """The hour of each bar on `zone`'s wall clock, numbered as the UTC hour it is in winter.

    Session filters were written as UTC hours measured in winter (London 07-10, New York kill
    zone 12-15). Fixed UTC hours slide by an hour against the session for the seven months of
    summer time (B4); this keeps the numbers and moves them with the market's own clock.
    """
    tz = ZoneInfo(zone)
    winter = tz.utcoffset(datetime(2025, 1, 15))  # northern-hemisphere standard time
    assert winter is not None  # noqa: S101
    local = index.tz_convert(zone)
    return np.asarray((local.hour - int(winter.total_seconds() // 3600)) % 24)


def is_market_open(t: datetime) -> bool:
    ny = t.astimezone(NEW_YORK)
    dow, hour = ny.weekday(), ny.hour
    if dow == _SATURDAY:
        return False
    if dow == _SUNDAY:
        return hour >= _OPEN_HOUR
    if dow == _FRIDAY:
        return hour < _CLOSE_HOUR
    return hour != _CLOSE_HOUR  # Mon–Thu daily break


def market_open_mask(index: pd.DatetimeIndex) -> "np.ndarray[Any, np.dtype[np.bool_]]":
    """Vectorised is_market_open for a UTC DatetimeIndex."""
    ny = index.tz_convert(NEW_YORK)
    dow = ny.dayofweek
    hour = ny.hour
    closed = (
        (dow == _SATURDAY)
        | ((dow == _SUNDAY) & (hour < _OPEN_HOUR))
        | ((dow == _FRIDAY) & (hour >= _CLOSE_HOUR))
        | ((dow < _FRIDAY) & (hour == _CLOSE_HOUR))
    )
    return np.asarray(~closed, dtype=bool)


def to_server_wall(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """UTC index → naive "server time" wall clock (NY + 7h)."""
    return index.tz_convert(NEW_YORK).tz_localize(None) + SERVER_OFFSET


def server_date(t: datetime) -> date:
    """The broker day containing the aware time `t` (server wall clock, NY + 7h)."""
    return (t.astimezone(NEW_YORK).replace(tzinfo=None) + SERVER_OFFSET).date()


def server_wall_to_utc(wall: datetime) -> datetime:
    """Naive server-time wall clock → aware UTC (inverse of to_server_wall)."""
    ny_wall = (wall - SERVER_OFFSET).replace(tzinfo=NEW_YORK)
    return ny_wall.astimezone(UTC)


def week_start_utc(t: datetime) -> datetime:
    """Start of the trading week containing `t`: Monday 00:00 server time (= Sunday 17:00 NY)."""
    ny = t.astimezone(NEW_YORK).replace(tzinfo=None)
    server = ny + SERVER_OFFSET
    monday = (server - timedelta(days=server.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return server_wall_to_utc(monday)
