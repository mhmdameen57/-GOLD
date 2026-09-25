"""Official release dates: Fed page parsing, New York → UTC, FRED dates, idempotent storage,
and the events frame the strategies receive."""

from datetime import UTC, date, datetime, time

import httpx
import pytest
from sqlalchemy import func, select

from app.data.events import load_event_frame
from app.data.jobs import sync_releases
from app.data.sources.release_calendar import (
    fetch_fred_releases,
    ny_to_utc,
    parse_fomc_statements,
)
from app.models.market import EconomicEvent

FED_HTML = """
<div class="fomc-meeting__month"><strong>January</strong></div>
<div class="fomc-meeting__date">30-31*</div>
<div class="col-lg-2"><strong>Statement:</strong><br>
<a href="/monetarypolicy/files/monetary20240131a1.pdf">PDF</a> |
<a href="/newsevents/pressreleases/monetary20240131a.htm">HTML</a></div>
<div class="col-lg-3"><a href="/newsevents/pressreleases/monetary20240131b.htm">Statement on
Longer-Run Goals and Monetary Policy Strategy</a></div>
<div class="fomc-meeting__date">22 (notation vote)</div>
<div class="col-lg-2"><a href="/newsevents/pressreleases/monetary20250822a.htm">Statement on
Longer-Run Goals</a></div>
<div class="col-lg-2"><strong>Statement:</strong><br>
<a href="/monetarypolicy/files/monetary20240320a1.pdf">PDF</a></div>
"""


def test_only_meeting_statements_are_rate_decisions() -> None:
    assert parse_fomc_statements(FED_HTML) == [date(2024, 1, 31), date(2024, 3, 20)]


def test_new_york_times_follow_daylight_saving() -> None:
    assert ny_to_utc(date(2024, 1, 11), time(8, 30)) == datetime(2024, 1, 11, 13, 30, tzinfo=UTC)
    assert ny_to_utc(date(2024, 7, 11), time(8, 30)) == datetime(2024, 7, 11, 12, 30, tzinfo=UTC)
    assert ny_to_utc(date(2024, 3, 20), time(14)) == datetime(2024, 3, 20, 18, 0, tzinfo=UTC)


async def test_fred_release_dates_request_and_future_dates_dropped() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "release_dates": [
                    {"date": "2024-01-11"},
                    {"date": "2024-02-13"},
                    {"date": "2999-01-01"},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await fetch_fred_releases(client, "KEY", "cpi", date(2024, 1, 1))
    # 2024-02-09 is the seasonal-factor revision: one CPI per month, the last
    assert seen["release_id"] == "10" and seen["realtime_start"] == "2024-01-01"
    assert [r.time for r in got] == [
        datetime(2024, 1, 11, 13, 30, tzinfo=UTC),
        datetime(2024, 2, 13, 13, 30, tzinfo=UTC),
    ]
    assert got[0].external_id == "cpi-2024-01-11"
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        await fetch_fred_releases(client, "", "cpi", date(2024, 1, 1))


async def test_sync_is_idempotent_and_the_events_frame_uses_official_rows_only(sessions) -> None:  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if "federalreserve" in str(request.url):
            return httpx.Response(200, text=FED_HTML)
        rid = request.url.params["release_id"]
        day = "2024-02-02" if rid == "50" else "2024-02-13"
        return httpx.Response(200, json={"release_dates": [{"date": day}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        counts = await sync_releases(sessions, client, "KEY", date(2024, 1, 1))
        again = await sync_releases(sessions, client, "KEY", date(2024, 1, 1))
    assert counts == again == {"fomc": 2, "cpi": 1, "nfp": 1}
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(EconomicEvent)) == 4
        s.add(  # a Forex Factory row for the same release must not duplicate it
            EconomicEvent(
                source="forexfactory",
                external_id="ff-1",
                time=datetime(2024, 2, 13, 13, 30, tzinfo=UTC),
                country="USD",
                title="CPI m/m",
                impact="high",
            )
        )
        await s.commit()
        frame = await load_event_frame(
            s, datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, tzinfo=UTC)
        )
    assert list(frame["kind"]) == ["fomc", "nfp", "cpi", "fomc"]
    assert frame.index[0] == datetime(2024, 1, 31, 19, 0, tzinfo=UTC)


async def test_without_a_fred_key_only_fomc_is_loaded(sessions) -> None:  # type: ignore[no-untyped-def]
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=FED_HTML))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await sync_releases(sessions, client, "", date(2024, 1, 1)) == {"fomc": 2}
