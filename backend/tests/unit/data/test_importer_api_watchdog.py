import json
from datetime import UTC, date, datetime, timedelta

import fakeredis
import pytest
from sqlalchemy import func, select

from app.data.importer import import_candles, rebuild_timeframes
from app.data.repository import last_candle_time, load_candles, upsert_candles
from app.data.sources.base import PriceSource
from app.data.types import Candle, Timeframe
from app.data.watchdog import STALE_FLAG, candle_gap, evaluate, last_tick_key, run_watchdog
from app.db import get_session
from app.models.market import CandleRow, EconomicEvent
from tests.unit.data.helpers import dukascopy_day, utc


class FixtureSource(PriceSource):
    """Serves the real Dukascopy fixture days; records requested windows."""

    name = "fixture"
    native_timeframes: tuple[Timeframe, ...] = ("M1",)

    def __init__(self) -> None:
        self.calls: list[tuple[datetime, datetime]] = []
        self.data = [
            c
            for d in (date(2024, 1, 3), date(2024, 1, 5), date(2024, 1, 7))
            for c in dukascopy_day(d)
        ]

    async def fetch_history(self, symbol, timeframe, start, end):  # type: ignore[no-untyped-def]
        self.calls.append((start, end))
        return [c for c in self.data if start <= c.time < end]


# --- Repository & importer ----------------------------------------------------------


async def test_upsert_is_idempotent_and_update_overwrites(session) -> None:  # type: ignore[no-untyped-def]
    c = Candle(utc(2024, 1, 3, 10), 10, 11, 9, 10.5, 1)
    await upsert_candles(session, "XAUUSD", "H1", [c, c])
    await upsert_candles(session, "XAUUSD", "H1", [Candle(c.time, 10, 12, 9, 11, 2)])  # ignored
    await session.commit()
    assert (await load_candles(session, "XAUUSD", "H1", c.time, c.time + timedelta(hours=1))) == [c]

    await upsert_candles(session, "XAUUSD", "H1", [Candle(c.time, 10, 12, 9, 11, 2)], update=True)
    await session.commit()
    [row] = await load_candles(session, "XAUUSD", "H1", c.time, c.time + timedelta(hours=1))
    assert (row.high, row.close, row.volume) == (12, 11, 2)
    assert row.time.tzinfo is not None


async def test_import_then_resume_and_rebuild(sessions) -> None:  # type: ignore[no-untyped-def]
    source = FixtureSource()
    progress: list[int] = []
    n = await import_candles(
        sessions,
        source,
        "XAUUSD",
        "M1",
        utc(2024, 1, 3),
        utc(2024, 1, 4),
        chunk=timedelta(hours=6),
        on_progress=lambda _t, total: progress.append(total),
    )
    assert n == 1380
    assert len(source.calls) == 4 and progress[-1] == 1380

    # Resume: a second run only asks for data after the last stored candle.
    source.calls.clear()
    assert (
        await import_candles(sessions, source, "XAUUSD", "M1", utc(2024, 1, 3), utc(2024, 1, 4))
        == 0
    )
    assert source.calls == []  # nothing left to fetch
    added = await import_candles(
        sessions, source, "XAUUSD", "M1", utc(2024, 1, 3), utc(2024, 1, 5, 1)
    )
    assert source.calls[0][0] == utc(2024, 1, 4)  # starts right after the last stored minute
    assert added == 60  # Friday 00:00–00:59 (Thursday isn't in the fixtures)

    counts = await rebuild_timeframes(sessions, "XAUUSD", utc(2024, 1, 3), utc(2024, 1, 4))
    # Only complete buckets before `end` (E11): Wednesday's 23 hours, the D1 session that closed
    # Wednesday 22:00 UTC (17:00 NY), no W1 (the week is still open), and none of Friday.
    assert counts["H1"] == 23 and counts["D1"] == 1 and counts["W1"] == 0
    async with sessions() as s:
        assert await last_candle_time(s, "XAUUSD", "M1") == utc(2024, 1, 5, 0, 59)
        total = await s.scalar(
            select(func.count()).select_from(CandleRow).where(CandleRow.timeframe == "M5")
        )
        assert total == 276  # 1380 minutes / 5: Friday's minutes are after `end`
        # Rebuilding again overwrites rather than duplicates.
    again = await rebuild_timeframes(sessions, "XAUUSD", utc(2024, 1, 3), utc(2024, 1, 4))
    assert again == counts
    # Through Friday 00:30: the D1 session that began Wednesday 22:00 is now complete, and
    # Friday's 00:00 hour is still forming.
    later = await rebuild_timeframes(sessions, "XAUUSD", utc(2024, 1, 3), utc(2024, 1, 5, 0, 30))
    assert later["H1"] == 23 and later["D1"] == 2 and later["W1"] == 0


async def test_rebuild_never_stores_the_forming_bucket(sessions) -> None:  # type: ignore[no-untyped-def]
    """E11: the live feed's backfill rebuilds up to `now`; the hour in progress used to be
    stored as a closed H1 with the minutes so far."""
    t = utc(2024, 1, 3, 10)
    minutes = [Candle(t + timedelta(minutes=i), 100, 101, 99, 100 + i / 100, 1) for i in range(95)]
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", minutes)
        await s.commit()
    now = t + timedelta(minutes=95, seconds=20)  # 11:35:20, the 11:35 minute forming
    counts = await rebuild_timeframes(sessions, "XAUUSD", t, now, ("M15", "H1"))
    async with sessions() as s:
        h1 = await load_candles(s, "XAUUSD", "H1", t, now)
        m15 = await load_candles(s, "XAUUSD", "M15", t, now)
    assert [c.time for c in h1] == [t]  # 11:00 is not over
    assert m15[-1].time == t + timedelta(hours=1, minutes=15)  # 11:30 is not over either
    assert counts == {"M15": 6, "H1": 1}


# --- API ---------------------------------------------------------------------------


@pytest.fixture
async def api(app, client, sessions):  # type: ignore[no-untyped-def]
    async def override():  # type: ignore[no-untyped-def]
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_session] = override
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", dukascopy_day(date(2024, 1, 3)))
        s.add(
            EconomicEvent(
                source="t",
                external_id="a",
                time=utc(2024, 1, 5, 13, 30),
                country="USD",
                title="Non-Farm Employment Change",
                impact="high",
            )
        )
        s.add(
            EconomicEvent(
                source="t",
                external_id="b",
                time=utc(2024, 1, 5, 15),
                country="EUR",
                title="ECB",
                impact="low",
            )
        )
        await s.commit()
    return client


async def test_candles_endpoint_latest_page_and_paging(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.get("/api/v1/candles", params={"tf": "M1", "limit": 3})
    assert res.status_code == 200
    body = res.json()
    assert body["symbol"] == "XAUUSD" and body["timeframe"] == "M1"
    times = [c["time"] for c in body["candles"]]
    last = int(utc(2024, 1, 3, 23, 59).timestamp())
    assert times == [last - 120, last - 60, last]  # newest page, oldest first

    older = await api.get("/api/v1/candles", params={"tf": "M1", "limit": 2, "to": times[0] - 1})
    assert [c["time"] for c in older.json()["candles"]] == [last - 240, last - 180]
    c0 = body["candles"][0]
    assert set(c0) == {"time", "open", "high", "low", "close", "volume"}


async def test_candles_endpoint_validation(api) -> None:  # type: ignore[no-untyped-def]
    assert (await api.get("/api/v1/candles", params={"tf": "H2"})).status_code == 422
    assert (await api.get("/api/v1/candles", params={"limit": 5001})).status_code == 422
    empty = await api.get("/api/v1/candles", params={"tf": "D1"})
    assert empty.json()["candles"] == []


async def test_events_endpoint_filters(api) -> None:  # type: ignore[no-untyped-def]
    params = {"from": "2024-01-05T00:00:00Z", "to": "2024-01-06T00:00:00Z"}
    res = await api.get("/api/v1/events", params=params)
    assert [e["title"] for e in res.json()["items"]] == ["Non-Farm Employment Change", "ECB"]
    res = await api.get("/api/v1/events", params={**params, "impact": "high", "country": "usd"})
    assert [e["country"] for e in res.json()["items"]] == ["USD"]


# --- Watchdog ------------------------------------------------------------------------

WED_NOON = utc(2024, 1, 3, 12)


@pytest.mark.parametrize(
    ("last_tick", "now", "was_stale", "stale", "transition"),
    [
        (WED_NOON - timedelta(seconds=30), WED_NOON, False, False, None),
        (WED_NOON - timedelta(seconds=121), WED_NOON, False, True, "stale"),
        (None, WED_NOON, False, True, "stale"),
        (WED_NOON - timedelta(seconds=300), WED_NOON, True, True, None),  # alert only once
        (WED_NOON - timedelta(seconds=5), WED_NOON, True, False, "recovered"),
        (None, utc(2024, 1, 6, 12), False, False, None),  # Saturday: never stale
        (None, utc(2024, 1, 5, 22, 5), True, False, "recovered"),  # market closed clears flag
        (None, utc(2024, 1, 7, 23, 1), False, False, None),  # grace right after Sunday open
    ],
)
def test_watchdog_evaluate(last_tick, now, was_stale, stale, transition) -> None:  # type: ignore[no-untyped-def]
    d = evaluate(last_tick, now, was_stale)
    assert (d.stale, d.transition) == (stale, transition)


async def test_watchdog_sets_flag_and_publishes_once() -> None:
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    pubsub = redis.pubsub()
    await pubsub.subscribe("events:system")  # the channel the Telegram bot and the WS listen to
    await pubsub.get_message(timeout=0.1)  # consume the subscribe confirmation
    await redis.set(last_tick_key("XAUUSD"), str((WED_NOON - timedelta(minutes=5)).timestamp()))

    first = await run_watchdog(redis, now=WED_NOON)
    second = await run_watchdog(redis, now=WED_NOON + timedelta(seconds=30))
    assert first.transition == "stale" and second.transition is None
    assert await redis.exists(STALE_FLAG)

    await redis.set(last_tick_key("XAUUSD"), str(WED_NOON.timestamp() + 55))
    recovered = await run_watchdog(redis, now=WED_NOON + timedelta(seconds=60))
    assert recovered.transition == "recovered"
    assert not await redis.exists(STALE_FLAG)

    messages = []
    while (m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)) is not None:
        messages.append(json.loads(m["data"]))
    assert [m["type"] for m in messages] == ["data.stale", "data.recovered"]
    assert all(m["channel"] == "system" for m in messages)  # the standard bus envelope
    assert messages[0]["data"]["last_tick"] == (WED_NOON - timedelta(minutes=5)).isoformat()
    await redis.aclose()


def _minutes(start: datetime, end: datetime) -> list[datetime]:
    return [start + timedelta(minutes=i) for i in range(int((end - start).total_seconds() // 60))]


def test_candle_gap_finds_the_hours_missed_while_asleep() -> None:
    start, end = utc(2024, 1, 3, 0), utc(2024, 1, 3, 12)  # Wednesday, market open
    hole = (utc(2024, 1, 3, 2), utc(2024, 1, 3, 9))
    stored = [t for t in _minutes(start, end) if not hole[0] <= t < hole[1]]
    gap = candle_gap(stored, start, end)
    assert gap == {"from": hole[0].isoformat(), "to": hole[1].isoformat(), "minutes": 7 * 60}


def test_candle_gap_ignores_quiet_minutes_and_closures() -> None:
    start, end = utc(2024, 1, 3, 0), utc(2024, 1, 3, 12)
    quiet = [t for t in _minutes(start, end) if t.minute % 10 not in (1, 2, 3, 4)]  # 4-min holes
    assert candle_gap(quiet, start, end) is None
    saturday = utc(2024, 1, 6, 0)
    assert candle_gap([], saturday, saturday + timedelta(hours=12)) is None
    # Wednesday 22:00-23:00 UTC is the daily break (17:00 NY in winter): not a hole.
    around_break = [t for t in _minutes(utc(2024, 1, 3, 20), utc(2024, 1, 3, 23)) if t.hour != 22]
    assert candle_gap(around_break, utc(2024, 1, 3, 20), utc(2024, 1, 3, 23)) is None


def test_utc_helper_is_aware() -> None:
    assert utc(2024, 1, 1).tzinfo is UTC
