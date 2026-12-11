from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from app.data.market_hours import (
    is_market_open,
    market_open_mask,
    server_wall_to_utc,
    week_start_utc,
)
from app.data.resample import bucket_starts, candles_to_frame, frame_to_candles, resample
from tests.unit.data.helpers import dukascopy_day, synthetic_m1, utc


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (utc(2024, 1, 3, 12), True),  # Wed midday
        (utc(2024, 1, 3, 22, 30), False),  # Wed 17:30 NY daily break (winter: UTC-5)
        (utc(2024, 1, 3, 23, 0), True),  # break over at 18:00 NY
        (utc(2024, 1, 5, 21, 59), True),  # Fri last minute
        (utc(2024, 1, 5, 22, 0), False),  # Fri 17:00 NY close
        (utc(2024, 1, 6, 12), False),  # Saturday
        (utc(2024, 1, 7, 22, 59), False),  # Sun before 18:00 NY
        (utc(2024, 1, 7, 23, 0), True),  # Sun open
        (utc(2024, 7, 10, 21, 30), False),  # summer (UTC-4): break is 21:00–22:00 UTC
        (utc(2024, 7, 10, 22, 0), True),
    ],
)
def test_is_market_open(t: datetime, expected: bool) -> None:
    assert is_market_open(t) is expected
    assert bool(market_open_mask(pd.DatetimeIndex([t]))[0]) is expected


def test_real_data_matches_the_market_schedule() -> None:
    """Every Dukascopy minute with volume is inside market hours, and vice versa."""
    for day in (date(2024, 1, 3), date(2024, 1, 5), date(2024, 1, 7)):
        candles = dukascopy_day(day)
        times = {c.time for c in candles}
        for minute in range(1440):
            t = utc(day.year, day.month, day.day) + timedelta(minutes=minute)
            assert (t in times) is is_market_open(t), t
    assert dukascopy_day(date(2024, 1, 6)) == []  # Saturday


def test_dukascopy_prices_are_scaled() -> None:
    c = dukascopy_day(date(2024, 1, 3))[0]
    assert c.time == utc(2024, 1, 3)
    assert (c.open, c.high, c.low, c.close) == (2059.475, 2059.545, 2059.155, 2059.155)


def test_server_time_conversions() -> None:
    from datetime import datetime as dt

    assert server_wall_to_utc(dt(2024, 1, 8, 0, 0)) == utc(2024, 1, 7, 22, 0)  # winter UTC+2
    assert server_wall_to_utc(dt(2024, 7, 8, 0, 0)) == utc(2024, 7, 7, 21, 0)  # summer UTC+3
    assert week_start_utc(utc(2024, 1, 10, 12)) == utc(2024, 1, 7, 22, 0)
    assert week_start_utc(utc(2024, 1, 7, 23, 30)) == utc(2024, 1, 7, 22, 0)


def test_bucket_alignment_winter_and_summer() -> None:
    idx = pd.DatetimeIndex([utc(2024, 1, 3, 9, 37), utc(2024, 7, 3, 9, 37)])
    assert list(bucket_starts(idx, "M15")) == [utc(2024, 1, 3, 9, 30), utc(2024, 7, 3, 9, 30)]
    # H4 on server time: winter 22,2,6,10… UTC; summer 21,1,5,9… UTC
    assert list(bucket_starts(idx, "H4")) == [utc(2024, 1, 3, 6), utc(2024, 7, 3, 9)]
    # D1 opens at 17:00 NY
    assert list(bucket_starts(idx, "D1")) == [utc(2024, 1, 2, 22), utc(2024, 7, 2, 21)]
    # W1 opens Sunday 17:00 NY
    assert list(bucket_starts(idx, "W1")) == [utc(2023, 12, 31, 22), utc(2024, 6, 30, 21)]


def test_resample_real_day_to_d1_and_h1() -> None:
    m1 = candles_to_frame(dukascopy_day(date(2024, 1, 3)))
    h1 = resample(m1, "H1")
    assert len(h1) == 23  # 24 hours minus the daily break
    first_hour = m1.loc[utc(2024, 1, 3, 0) : utc(2024, 1, 3, 0, 59)]
    row = h1.loc[utc(2024, 1, 3, 0)]
    assert row.open == first_hour.open.iloc[0]
    assert row.close == first_hour.close.iloc[-1]
    assert row.high == first_hour.high.max()
    assert row.low == first_hour.low.min()
    assert row.volume == pytest.approx(first_hour.volume.sum())

    d1 = resample(m1, "D1")
    # 00:00–22:00 UTC belongs to the session opened 2024-01-02 22:00; 23:00+ starts the next.
    assert list(d1.index) == [utc(2024, 1, 2, 22), utc(2024, 1, 3, 22)]
    assert d1.iloc[0].high == m1.loc[: utc(2024, 1, 3, 21, 59)].high.max()


def test_resample_round_trip_and_empty() -> None:
    m1 = candles_to_frame(synthetic_m1(utc(2024, 1, 3, 10), 30))
    m5 = resample(m1, "M5")
    assert len(m5) == 6
    candles = frame_to_candles(m5)
    assert candles[0].time == utc(2024, 1, 3, 10)
    assert resample(m1.iloc[0:0], "H1").empty


def test_session_hours_follow_the_market_clock_numbered_as_winter_utc() -> None:
    """B4: London opens 08:00 local, 08:00 UTC in winter and 07:00 UTC in summer."""
    from app.data.market_hours import session_hours

    idx = pd.DatetimeIndex(["2026-01-14 08:00", "2026-07-15 07:00", "2026-07-15 08:00"], tz="UTC")
    assert list(session_hours(idx, "Europe/London")) == [8, 8, 9]
    # New York (UTC-5 in winter): its 07:00 open is hour 12 in winter and in summer alike.
    ny = pd.DatetimeIndex(["2026-01-14 12:00", "2026-07-15 11:00"], tz="UTC")
    assert list(session_hours(ny, "America/New_York")) == [12, 12]
