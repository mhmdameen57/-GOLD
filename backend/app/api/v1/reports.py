"""Daily market report (P6-T04): latest / recent, and an admin "generate now"."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.deps import AdminUser, RedisDep, Session
from app.models.ai import DailyReport

router = APIRouter(tags=["reports"])


@router.get("/reports/daily")
async def list_reports(
    session: Session, limit: Annotated[int, Query(ge=1, le=60)] = 7
) -> dict[str, Any]:
    from app.ai.report import report_to_dict

    rows = await session.scalars(select(DailyReport).order_by(DailyReport.day.desc()).limit(limit))
    return {"items": [report_to_dict(r) for r in rows]}


@router.post("/reports/daily", status_code=201)
async def generate_report(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    """Build today's report now (replacing today's, if any) and send it to Telegram."""
    from app.ai.client import ClaudeClient
    from app.ai.report import generate_daily_report, report_to_dict
    from app.config import get_settings

    s = get_settings()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)  # same database
    client = ClaudeClient.from_settings(sessions, redis) if s.ai_report_enabled else None
    row = await generate_daily_report(
        sessions,
        redis,
        client,
        datetime.now(UTC),
        symbol=s.symbol,
        tz=s.report_timezone,
        force=True,
    )
    assert row is not None  # noqa: S101 — force always writes
    return report_to_dict(row)
