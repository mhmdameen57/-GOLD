"""Broker execution API (P5-T07/T09). Orders are never sent from the API process: requests are
queued for the execution worker (app.execution.worker), which runs next to the MT5 terminal.

POST /signals/{id}/execute               queue "execute" (202); the result arrives over the
                                         websocket (execution.result) and in GET /executions
GET  /execution/status                   broker connection, account, demo/live, trade permission
GET  /executions                         executed orders, newest first
GET  /strategy-configs/{name}/eligibility  why a strategy may (not) run in auto mode
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select

from app.api.deps import AdminUser, RedisDep, Session, actor
from app.core.audit import audit
from app.core.errors import AppError
from app.data.types import as_utc
from app.execution.modes import strategy_eligibility
from app.execution.service import execution_to_dict
from app.execution.worker import COMMANDS_KEY, STATUS_KEY
from app.models.execution import Execution
from app.models.signals import Signal
from app.signals.config import load_configs, load_settings

router = APIRouter(tags=["execution"])

STATUS_FRESH = timedelta(seconds=30)


async def broker_status(redis: Redis) -> dict[str, Any]:
    """Last status the worker wrote; `ready` = connected, fresh and allowed to trade."""
    try:
        raw = await redis.get(STATUS_KEY)
    except RedisError:
        raw = None
    status: dict[str, Any] = json.loads(raw) if raw else {"connected": False}
    at = str(status.get("at") or "")
    fresh = bool(at) and datetime.now(UTC) - datetime.fromisoformat(at) <= STATUS_FRESH
    status["fresh"] = fresh
    status["ready"] = bool(fresh and status.get("connected") and status.get("trade_allowed"))
    return status


async def queue_command(redis: Redis, command: dict[str, Any]) -> None:
    await redis.rpush(COMMANDS_KEY, json.dumps(command))  # type: ignore[misc]


@router.get("/execution/status")
async def get_execution_status(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    settings = await load_settings(session)
    return {"mode": settings.execution_mode, "broker": await broker_status(redis)}


@router.post("/signals/{signal_id}/execute", status_code=202)
async def execute_signal(
    signal_id: uuid.UUID, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    existing = await session.scalar(select(Execution).where(Execution.signal_id == signal_id))
    if existing is not None:
        return {"queued": False, "execution": execution_to_dict(existing)}
    signal = await session.get(Signal, signal_id)
    if signal is None:
        raise AppError("NOT_FOUND", "Signal not found", 404)
    settings = await load_settings(session)
    if settings.execution_mode == "signals_only":
        raise AppError("EXECUTION_DISABLED", "Execution mode is signals only", 409)
    if signal.status != "active" or as_utc(signal.valid_until) <= datetime.now(UTC):
        raise AppError("SIGNAL_NOT_ACTIVE", f"a {signal.status} signal cannot be executed", 409)
    status = await broker_status(redis)
    if not status["ready"]:
        raise AppError(
            "BROKER_DISCONNECTED",
            "The execution worker is not connected to a broker that allows trading",
            409,
            {"broker": status},
        )
    who = actor(user)
    await queue_command(redis, {"op": "execute", "signal_id": str(signal_id), "actor": who})
    await audit(
        session,
        actor=who,
        action="execution.queued",
        entity="signal",
        entity_id=str(signal_id),
    )
    await session.commit()
    return {"queued": True, "execution": None}


@router.get("/executions")
async def list_executions(
    session: Session,
    _: AdminUser,
    signal_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    stmt = select(Execution)
    if signal_id is not None:
        stmt = stmt.where(Execution.signal_id == signal_id)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await session.scalars(
        stmt.order_by(Execution.created_at.desc()).offset(offset).limit(limit)
    )
    return {"items": [execution_to_dict(e) for e in rows], "total": total}


@router.get("/strategy-configs/{name}/eligibility")
async def get_eligibility(name: str, session: Session, redis: RedisDep) -> dict[str, Any]:
    config = (await load_configs(session)).get(name)
    if config is None:
        raise AppError("NOT_FOUND", f"unknown strategy {name!r}", 404)
    return await strategy_eligibility(session, redis, config)
