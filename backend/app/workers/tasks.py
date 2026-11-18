"""Periodic data tasks. Each runs an async job in a fresh event loop (Celery workers are sync)."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from app.config import get_settings
from app.core.events import beat
from app.data import jobs
from app.data.sources.fred import FredClient
from app.data.watchdog import run_watchdog
from app.db import dispose_engine, get_sessionmaker
from app.redis_client import close_redis, get_redis
from app.signals.tracking import expire_signals
from app.workers.celery_app import celery_app

log = structlog.get_logger()


def _run[T](factory: Callable[[], Awaitable[T]]) -> T:
    async def wrapper() -> T:
        try:
            return await factory()
        finally:
            # Engines/clients are bound to the loop; dispose them before asyncio.run closes it.
            await dispose_engine()
            await close_redis()

    return asyncio.run(wrapper())


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30, headers={"User-Agent": "gold-platform/0.1"})


@celery_app.task(name="data.sync_fred")  # type: ignore[untyped-decorator]
def sync_fred() -> dict[str, int]:
    if not get_settings().fred_api_key:
        log.warning("fred_skipped", reason="FRED_API_KEY not set")
        return {}

    async def job() -> dict[str, int]:
        async with _http() as client:
            return await jobs.sync_fred(
                get_sessionmaker(), FredClient(get_settings().fred_api_key, client)
            )

    return _run(job)


@celery_app.task(name="data.sync_calendar")  # type: ignore[untyped-decorator]
def sync_calendar() -> int:
    async def job() -> int:
        async with _http() as client:
            return await jobs.sync_calendar(get_sessionmaker(), client)

    return _run(job)


@celery_app.task(name="data.sync_news")  # type: ignore[untyped-decorator]
def sync_news() -> int:
    async def job() -> int:
        async with _http() as client:
            return await jobs.sync_news(
                get_sessionmaker(), client, get_settings().news_feeds or None
            )

    return _run(job)


@celery_app.task(name="data.watchdog")  # type: ignore[untyped-decorator]
def watchdog() -> dict[str, Any]:
    async def job() -> dict[str, Any]:
        await beat(get_redis(), "scheduler")  # beat + worker are alive if this runs every 30 s
        decision = await run_watchdog(get_redis(), get_settings().symbol)
        return {"stale": decision.stale, "transition": decision.transition}

    return _run(job)


@celery_app.task(name="signals.expire")  # type: ignore[untyped-decorator]
def expire() -> int:
    """Wall-clock expiry: the engine worker only expires on M1 closes, which stop at the weekend."""

    async def job() -> int:
        async with get_sessionmaker()() as session:
            return await expire_signals(session, get_redis(), datetime.now(UTC))

    return _run(job)


@celery_app.task(name="backtest.run", time_limit=3600)  # type: ignore[untyped-decorator]
def run_backtest_task(run_id: str) -> str:
    import uuid

    from app.backtest.runner import execute_run

    async def job() -> str:
        await execute_run(get_sessionmaker(), uuid.UUID(run_id))
        return run_id

    return _run(job)


# --- AI layer (P6) ------------------------------------------------------------------------------


@celery_app.task(name="ai.sentiment")  # type: ignore[untyped-decorator]
def score_news() -> int:
    """Score new headlines (P6-T02); a no-op without ANTHROPIC_API_KEY or when switched off."""
    settings = get_settings()
    if not settings.ai_sentiment_enabled:
        return 0

    async def job() -> int:
        from app.ai.client import ClaudeClient
        from app.ai.sentiment import score_pending

        client = ClaudeClient.from_settings(get_sessionmaker(), get_redis())
        if not client.available:
            return 0
        return await score_pending(get_sessionmaker(), client, datetime.now(UTC))

    return _run(job)


@celery_app.task(name="ai.learning_report")  # type: ignore[untyped-decorator]
def learning_report() -> int:
    """The weekly learning report (app.ai.learning); returns the number of suggestions."""

    async def job() -> int:
        from app.ai.learning import generate_learning_report

        async with get_sessionmaker()() as s:
            report = await generate_learning_report(s, get_redis(), datetime.now(UTC))
        return len(report["suggestions"])

    return _run(job)


@celery_app.task(name="ai.daily_report")  # type: ignore[untyped-decorator]
def daily_report() -> str | None:
    """Checked every 10 min: builds today's report once it is REPORT_HOUR local (P6-T04). Missing
    the exact minute (machine asleep) only delays it — it is sent on the next check that day."""
    settings = get_settings()

    async def job() -> str | None:
        from app.ai.client import ClaudeClient
        from app.ai.report import due, generate_daily_report

        now = datetime.now(UTC)
        if not due(now, settings.report_timezone, settings.report_hour):
            return None
        client = (
            ClaudeClient.from_settings(get_sessionmaker(), get_redis())
            if settings.ai_report_enabled
            else None
        )
        row = await generate_daily_report(
            get_sessionmaker(),
            get_redis(),
            client,
            now,
            symbol=settings.symbol,
            tz=settings.report_timezone,
        )
        return row.day.isoformat() if row else None

    return _run(job)
