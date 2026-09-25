from datetime import date, timedelta

import pandas as pd

from app.data.market_hours import market_open_mask
from app.data.resample import candles_to_frame, resample
from app.data.types import Candle
from app.data.validator import (
    check_ohlc,
    compare_with_m1,
    find_gaps,
    find_spikes,
    validate_frames,
)
from tests.unit.data.helpers import dukascopy_day, utc


def _real_week() -> pd.DataFrame:
    days = [date(2024, 1, 3), date(2024, 1, 5), date(2024, 1, 7)]
    return candles_to_frame([c for d in days for c in dukascopy_day(d)])


def test_real_day_is_complete() -> None:
    m1 = candles_to_frame(dukascopy_day(date(2024, 1, 3)))
    expected, present, gaps, holidays = find_gaps(m1, "M1", utc(2024, 1, 3), utc(2024, 1, 4))
    assert expected == present == 1380
    assert gaps == [] and holidays == []


def test_missing_minutes_are_reported_as_one_gap() -> None:
    m1 = candles_to_frame(dukascopy_day(date(2024, 1, 3)))
    holed = m1.drop(m1.loc[utc(2024, 1, 3, 10, 0) : utc(2024, 1, 3, 10, 9)].index)
    expected, present, gaps, _ = find_gaps(holed, "M1", utc(2024, 1, 3), utc(2024, 1, 4))
    assert expected - present == 10
    assert len(gaps) == 1
    assert gaps[0].missing == 10
    assert gaps[0].start == utc(2024, 1, 3, 10, 0).isoformat()
    assert gaps[0].end == utc(2024, 1, 3, 10, 10).isoformat()


def _hourly_week(skip_start, skip_end) -> pd.DataFrame:  # type: ignore[no-untyped-def]
    """H1 candles for every open hour Sun 2024-01-07 → Sat 01-13, except [skip_start, skip_end)."""
    idx = pd.date_range(utc(2024, 1, 7), utc(2024, 1, 13), freq="1h", inclusive="left")
    idx = idx[market_open_mask(idx) & ~((idx >= skip_start) & (idx < skip_end))]
    return candles_to_frame([Candle(t.to_pydatetime(), 10, 11, 9, 10, 1) for t in idx])


def test_whole_missing_session_is_a_holiday_not_a_gap() -> None:
    # The session for server-day Wed 2024-01-10 runs Tue 23:00 → Wed 22:00 UTC (winter).
    df = _hourly_week(utc(2024, 1, 9, 23), utc(2024, 1, 10, 22))
    expected, present, gaps, holidays = find_gaps(df, "H1", utc(2024, 1, 7), utc(2024, 1, 13))
    assert holidays == ["2024-01-10"]
    assert gaps == []
    assert expected == present == 5 * 23 - 23  # five 23-hour sessions minus the holiday


def test_partial_session_is_a_gap() -> None:
    df = _hourly_week(utc(2024, 1, 10, 2), utc(2024, 1, 10, 8))
    expected, present, gaps, holidays = find_gaps(df, "H1", utc(2024, 1, 7), utc(2024, 1, 13))
    assert holidays == []
    assert [g.missing for g in gaps] == [6]
    assert expected - present == 6


def test_ohlc_errors_and_duplicates() -> None:
    good = Candle(utc(2024, 1, 3, 10), 10, 11, 9, 10.5, 1)
    bad = Candle(utc(2024, 1, 3, 10, 1), 10, 9.5, 9, 10.5, 1)  # high < close
    df = candles_to_frame([good, bad, good])
    assert check_ohlc(df) == [utc(2024, 1, 3, 10, 1).isoformat()]
    report = validate_frames({"M1": df}, utc(2024, 1, 3, 10), utc(2024, 1, 3, 10, 2))[0]
    assert report.duplicates == 1
    assert not report.passed


def test_spike_detection() -> None:
    candles = [
        Candle(utc(2024, 1, 3, 10) + timedelta(minutes=i), 100, 100.2, 99.8, 100, 1)
        for i in range(20)
    ]
    candles.append(Candle(utc(2024, 1, 3, 10, 20), 100, 110, 100, 110, 1))  # +10 vs ATR≈0.4
    spikes = find_spikes(candles_to_frame(candles))
    assert len(spikes) == 1
    assert spikes[0]["time"] == utc(2024, 1, 3, 10, 20).isoformat()


def test_consistency_with_m1() -> None:
    m1 = _real_week()
    h1 = resample(m1, "H1")
    assert compare_with_m1(h1, m1, "H1") == []
    tampered = h1.copy()
    tampered.iloc[3, tampered.columns.get_loc("close")] *= 1.01
    assert len(compare_with_m1(tampered, m1, "H1")) == 1


def test_full_report_on_real_data_passes() -> None:
    m1 = candles_to_frame(dukascopy_day(date(2024, 1, 3)))
    frames = {"M1": m1, **{tf: resample(m1, tf) for tf in ("M5", "M15", "H1", "H4", "D1")}}
    reports = validate_frames(frames, utc(2024, 1, 3), utc(2024, 1, 4))
    assert [r.timeframe for r in reports] == ["M1", "M5", "M15", "H1", "H4", "D1"]
    assert all(r.passed for r in reports), [
        (r.timeframe, r.completeness, r.gaps[:1]) for r in reports
    ]
    assert reports[0].completeness == 1.0
