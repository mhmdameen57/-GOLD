"""P1 data layer against real PostgreSQL + TimescaleDB (CI). Enable with INTEGRATION=1."""

import os
from datetime import date

import httpx
import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.data import jobs
from app.data.importer import rebuild_timeframes
from app.data.repository import latest_candles, upsert_candles
from app.data.sources.calendar import normalize
from app.data.types import Candle
from app.db import dispose_engine, get_sessionmaker
from app.models.market import CandleRow, EconomicEvent, NewsItem
from tests.unit.data.helpers import FIXTURES, dukascopy_day, utc

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1", reason="INTEGRATION=1 not set")

SYMBOL = "XAUUSD_IT"  # isolated from real data


@pytest.fixture(autouse=True)
async def _cleanup():  # type: ignore[no-untyped-def]
    yield
    async with get_sessionmaker()() as s:
        await s.execute(delete(CandleRow).where(CandleRow.symbol == SYMBOL))
        await s.execute(delete(EconomicEvent).where(EconomicEvent.source == "forexfactory"))
        await s.execute(delete(NewsItem))
        await s.commit()
    await dispose_engine()


async def test_candles_is_a_compressed_hypertable() -> None:
    async with get_sessionmaker()() as s:
        hyper = await s.scalar(
            text(
                "SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name = 'candles'"
            )
        )
        policy = await s.scalar(
            text(
                "SELECT count(*) FROM timescaledb_information.jobs "
                "WHERE hypertable_name = 'candles' AND proc_name = 'policy_compression'"
            )
        )
    assert hyper == 1
    assert policy == 1


async def test_upsert_rebuild_and_query_on_postgres() -> None:
    sessions = get_sessionmaker()
    day = dukascopy_day(date(2024, 1, 3))
    async with sessions() as s:
        await upsert_candles(s, SYMBOL, "M1", day)
        await upsert_candles(s, SYMBOL, "M1", day)  # idempotent
        await s.commit()
        assert await s.scalar(
            select(func.count()).select_from(CandleRow).where(CandleRow.symbol == SYMBOL)
        ) == len(day)

    counts = await rebuild_timeframes(sessions, SYMBOL, utc(2024, 1, 3), utc(2024, 1, 4))
    # The D1 session that opened Wednesday 22:00 UTC is still open at `end`: not stored (E11).
    assert counts["H1"] == 23 and counts["D1"] == 1
    async with sessions() as s:
        last3 = await latest_candles(s, SYMBOL, "M1", limit=3)
        assert [c.time for c in last3] == [
            utc(2024, 1, 3, 23, 57),
            utc(2024, 1, 3, 23, 58),
            utc(2024, 1, 3, 23, 59),
        ]
        d1 = await latest_candles(s, SYMBOL, "D1")
        assert [c.time for c in d1] == [utc(2024, 1, 2, 22)]


async def test_ohlc_check_constraint_rejects_bad_bars() -> None:
    async with get_sessionmaker()() as s:
        with pytest.raises(IntegrityError):
            await upsert_candles(
                s, SYMBOL, "M1", [Candle(utc(2024, 1, 3), 10, 9, 8, 9.5, 1)]
            )  # high < open
        await s.rollback()


async def test_calendar_and_news_sync_on_postgres() -> None:
    import json

    events = json.loads((FIXTURES / "ff_calendar.json").read_text())
    duplicated = [*events, events[0]]  # the feed can repeat an event; must not break the upsert
    unique = len({normalize(e).external_id for e in events})
    rss = (FIXTURES / "news_rss.xml").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if "faireconomy" in str(request.url):
            return httpx.Response(200, json=duplicated)
        return httpx.Response(200, content=rss)

    sessions = get_sessionmaker()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await jobs.sync_calendar(sessions, client) == unique
        assert await jobs.sync_calendar(sessions, client) == unique  # upsert, no duplicates
        first = await jobs.sync_news(sessions, client, ["https://news.test/rss"])
        second = await jobs.sync_news(sessions, client, ["https://news.test/rss"])
    assert first > 0 and second == 0
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(EconomicEvent)) == unique


async def test_backtest_run_jsonb_roundtrip() -> None:
    from app.models.backtest import BacktestRun

    async with get_sessionmaker()() as s:
        run = BacktestRun(
            strategy="trend_pullback",
            start=utc(2024, 1, 1),
            end=utc(2024, 6, 1),
            params={"rsi_low": 35},
            costs={"spread_normal": 0.3},
            config={"risk_percent": 1},
            metrics={"profit_factor": None, "trades": 0},
            trades={"items": [{"pnl": -1.5}]},
        )
        s.add(run)
        await s.commit()
        loaded = await s.get(BacktestRun, run.id)
        assert loaded is not None
        assert loaded.status == "queued" and loaded.mode == "single"
        assert loaded.trades == {"items": [{"pnl": -1.5}]}
        assert loaded.metrics == {"profit_factor": None, "trades": 0}
        await s.delete(loaded)
        await s.commit()
