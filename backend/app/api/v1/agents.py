"""Agents committee: its configuration, the verdicts on a signal, and the selection report."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.ai.agents.committee import stage_settings
from app.ai.agents.report import committee_report
from app.ai.agents.stages import STAGES
from app.api.deps import AdminUser, Session
from app.data.types import as_utc
from app.models.ai import AgentReview

router = APIRouter(tags=["agents"])


def review_to_dict(r: AgentReview) -> dict[str, Any]:
    return {
        "id": r.id,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "signal_id": str(r.signal_id) if r.signal_id else None,
        "strategy": r.strategy,
        "timeframe": r.timeframe,
        "candle_time": as_utc(r.candle_time).isoformat(),
        "direction": r.direction,
        "mode": r.mode,
        "decision": r.decision,
        "confidence": r.confidence,
        "summary": r.summary,
        "stages": r.stages,
        "elapsed_ms": r.elapsed_ms,
        "outcome": r.outcome,
        "result_r": r.result_r,
    }


@router.get("/agents/config")
async def agents_config(_: AdminUser) -> dict[str, Any]:
    """Which stages have a key and which model each uses (never the keys themselves)."""
    from app.config import get_settings

    s = get_settings()
    stages = []
    for stage in STAGES:
        key, model = stage_settings(s, stage)
        own = bool(getattr(s, f"agent_{stage}_api_key", ""))
        stages.append({"stage": stage, "model": model, "has_key": bool(key), "own_key": own})
    return {
        "mode": s.agents_mode,
        "fail_open": s.agents_fail_open,
        "deadline_seconds": s.agents_deadline_seconds,
        "stages": stages,
    }


@router.get("/agents/reviews")
async def agents_reviews(
    session: Session,
    signal_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    q = select(AgentReview).order_by(AgentReview.id.desc()).limit(limit)
    if signal_id is not None:
        q = q.where(AgentReview.signal_id == signal_id)
    return {"items": [review_to_dict(r) for r in await session.scalars(q)]}


@router.get("/agents/report")
async def agents_report(
    session: Session,
    _: AdminUser,
    strategy: str | None = None,
    since: datetime | None = None,
) -> dict[str, Any]:
    return await committee_report(session, strategy, as_utc(since) if since else None)
