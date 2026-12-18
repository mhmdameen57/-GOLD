"""Signals, strategy switches, engine settings, kill switch and audit API (P3-T08/09/13)."""

import secrets
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AdminUser, RedisDep, Session, actor, redis_dep
from app.core.audit import audit
from app.core.errors import AppError
from app.core.events import publish
from app.data.types import as_utc
from app.execution.modes import strategy_eligibility
from app.models.audit import AuditLog
from app.models.signals import SIGNAL_STATUSES, EngineSettings, Signal, StrategyConfig, TelegramLink
from app.risk.kill_switch import get_state, set_state
from app.risk.sizing import MAX_RISK_PERCENT
from app.signals.config import load_configs, load_settings
from app.signals.lifecycle import can_transition
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY
from app.strategies.rules import RulesError, changed_rules, default_rules, live_rules

router = APIRouter(tags=["signals"])

TELEGRAM_TOKEN_TTL = 600
__all__ = ["redis_dep", "router"]  # redis_dep is re-exported for existing imports/overrides


# --- Signals -----------------------------------------------------------------------------


class SignalsPage(BaseModel):
    items: list[dict[str, Any]]
    total: int


@router.get("/signals", response_model=SignalsPage)
async def list_signals(
    session: Session,
    status: Annotated[str | None, Query(pattern="^[a-z_]+(,[a-z_]+)*$")] = None,
    strategy: str | None = None,
    direction: Literal["BUY", "SELL"] | None = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    stmt = select(Signal)
    if status:
        statuses = status.split(",")
        unknown = set(statuses) - set(SIGNAL_STATUSES)
        if unknown:
            raise AppError("VALIDATION_ERROR", f"unknown status {sorted(unknown)}", 422)
        stmt = stmt.where(Signal.status.in_(statuses))
    if strategy:
        stmt = stmt.where(Signal.strategy == strategy)
    if direction:
        stmt = stmt.where(Signal.direction == direction)
    if from_:
        stmt = stmt.where(Signal.candle_time >= as_utc(from_))
    if to:
        stmt = stmt.where(Signal.candle_time <= as_utc(to))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await session.scalars(
        stmt.order_by(Signal.candle_time.desc()).offset(offset).limit(limit)
    )
    return {"items": [signal_to_dict(s) for s in rows], "total": total}


async def _signal(session: AsyncSession, signal_id: uuid.UUID) -> Signal:
    s = await session.get(Signal, signal_id)
    if s is None:
        raise AppError("NOT_FOUND", "Signal not found", 404)
    return s


@router.get("/signals/{signal_id}")
async def get_signal(signal_id: uuid.UUID, session: Session) -> dict[str, Any]:
    s = await _signal(session, signal_id)
    trail = await session.scalars(
        select(AuditLog)
        .where(AuditLog.entity == "signal", AuditLog.entity_id == str(signal_id))
        .order_by(AuditLog.time)
    )
    return {
        **signal_to_dict(s),
        "audit": [
            {
                "time": as_utc(a.time).isoformat(),
                "action": a.action,
                "actor": a.actor,
                "reason": a.reason,
                "payload": a.payload,
            }
            for a in trail
        ],
    }


@router.post("/signals/{signal_id}/cancel")
async def cancel_signal(
    signal_id: uuid.UUID, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    s = await _signal(session, signal_id)
    if not can_transition(s.status, "cancelled"):
        raise AppError("INVALID_STATE", f"a {s.status} signal cannot be cancelled", 409)
    s.status = "cancelled"
    await audit(
        session,
        actor=actor(user),
        action="signal.cancelled",
        entity="signal",
        entity_id=str(s.id),
    )
    await session.commit()
    await session.refresh(s)
    data = signal_to_dict(s)
    await publish(redis, "signals", "signal.updated", data)
    return data


# --- Strategy switches (FR-SIG-02) ---------------------------------------------------------


class StrategyUpdate(BaseModel):
    enabled: bool | None = None
    execution_enabled: bool | None = None
    weight: float | None = Field(None, ge=0, le=5)
    params: dict[str, Any] | None = None
    # Live trading rules (app.strategies.rules): the full set or only some; {} = the code's.
    rules: dict[str, Any] | None = None


def _config_dict(c: StrategyConfig) -> dict[str, Any]:
    cls = REGISTRY[c.name]
    return {
        "name": c.name,
        "timeframe": cls.timeframe,
        "enabled": c.enabled,
        "execution_enabled": c.execution_enabled,
        "weight": c.weight,
        "params": {**cls.Params().model_dump(), **(c.params or {})},
        "disabled_reason": c.disabled_reason,
        "rules": live_rules(cls, c.rules),
        "default_rules": default_rules(cls),
    }


@router.get("/strategy-configs")
async def list_strategy_configs(session: Session) -> list[dict[str, Any]]:
    return [_config_dict(c) for _, c in sorted((await load_configs(session)).items())]


@router.put("/strategy-configs/{name}")
async def update_strategy_config(
    name: str, body: StrategyUpdate, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    config = (await load_configs(session)).get(name)
    if config is None:
        raise AppError("NOT_FOUND", f"unknown strategy {name!r}", 404)
    before = _config_dict(config)
    if body.params is not None:
        try:
            REGISTRY[name].Params(**body.params)
        except ValidationError as exc:
            raise AppError(
                "VALIDATION_ERROR",
                "invalid strategy parameters",
                422,
                {"errors": exc.errors(include_url=False)},
            ) from exc
        config.params = body.params
    if body.rules is not None:
        try:
            config.rules = changed_rules(REGISTRY[name], body.rules)
        except ValidationError as exc:
            raise AppError(
                "VALIDATION_ERROR",
                "invalid strategy rules",
                422,
                {"errors": exc.errors(include_url=False)},
            ) from exc
        except RulesError as exc:
            raise AppError("VALIDATION_ERROR", str(exc), 422) from exc
    if body.enabled is not None:
        config.enabled = body.enabled
        config.disabled_reason = None if body.enabled else "USER"
    if body.execution_enabled:
        # Auto execution only for strategies that earned it (P5-T07).
        eligibility = await strategy_eligibility(session, redis, config)
        if not eligibility["eligible"]:
            raise AppError(
                "NOT_ELIGIBLE", f"{name} is not eligible for auto execution", 409, eligibility
            )
    if body.execution_enabled is not None:
        config.execution_enabled = body.execution_enabled
    if body.weight is not None:
        config.weight = body.weight
    after = _config_dict(config)
    await audit(
        session,
        actor=actor(user),
        action="strategy.updated",
        entity="strategy",
        entity_id=name,
        payload={"before": before, "after": after},
    )
    await session.commit()
    return after


# --- Engine settings ---------------------------------------------------------------------------


class EngineSettingsIO(BaseModel):
    min_confidence: float = Field(ge=0, le=1)
    news_filter_minutes: int = Field(ge=0, le=240)
    news_countries: str = Field(pattern=r"^[A-Z]{3}(,[A-Z]{3})*$")
    max_spread_multiple: float = Field(ge=0, le=20)
    risk_percent: Decimal = Field(gt=0, le=MAX_RISK_PERCENT)
    daily_loss_limit_percent: Decimal = Field(gt=0, le=10)
    weekly_loss_limit_percent: Decimal = Field(gt=0, le=20)
    max_open_trades: int = Field(ge=1, le=10)
    min_risk_reward: Decimal = Field(ge=0, le=10)
    account_balance: Decimal = Field(gt=0, le=Decimal("100000000"))
    health_window: int = Field(ge=10, le=500)
    health_min_profit_factor: float = Field(ge=0, le=5)
    allowed_sessions: str = Field(pattern=r"^(asia|london|new_york)(,(asia|london|new_york))*$")


def _settings_dict(s: EngineSettings) -> dict[str, Any]:
    return EngineSettingsIO.model_validate(s, from_attributes=True).model_dump(mode="json")


@router.get("/engine/settings")
async def get_engine_settings(session: Session) -> dict[str, Any]:
    return _settings_dict(await load_settings(session))


@router.put("/engine/settings")
async def put_engine_settings(
    body: EngineSettingsIO, session: Session, user: AdminUser
) -> dict[str, Any]:
    settings = await load_settings(session)
    before = _settings_dict(settings)
    for key, value in body.model_dump().items():
        setattr(settings, key, value)
    after = _settings_dict(settings)
    await audit(
        session,
        actor=actor(user),
        action="settings.updated",
        entity="engine_settings",
        entity_id="1",
        payload={"before": before, "after": after},
    )
    await session.commit()
    return after


# --- Kill switch (FR-RSK-10) -------------------------------------------------------------------


class KillSwitchIn(BaseModel):
    active: bool
    close_positions: bool = False


@router.get("/kill-switch")
async def get_kill_switch(session: Session, redis: RedisDep) -> dict[str, Any]:
    return (await get_state(redis, session)).to_dict()


@router.post("/kill-switch")
async def post_kill_switch(
    body: KillSwitchIn, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    state = await set_state(
        redis, session, active=body.active, actor=actor(user), close_positions=body.close_positions
    )
    return state.to_dict()


# --- Audit (FR-RSK-11) ----------------------------------------------------------------------------


@router.get("/audit")
async def get_audit(
    session: Session,
    _: AdminUser,
    entity: str | None = None,
    entity_id: str | None = None,
    action: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    stmt = select(AuditLog)
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
    if entity_id:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    rows = await session.scalars(stmt.order_by(AuditLog.id.desc()).limit(limit))
    return [
        {
            "id": a.id,
            "time": as_utc(a.time).isoformat(),
            "actor": a.actor,
            "action": a.action,
            "entity": a.entity,
            "entity_id": a.entity_id,
            "reason": a.reason,
            "payload": a.payload,
        }
        for a in rows
    ]


# --- Telegram linking (P3-T11) ---------------------------------------------------------------


@router.post("/telegram/link")
async def create_telegram_link(redis: RedisDep, user: AdminUser) -> dict[str, Any]:
    """One-time token: send `/start <token>` to the bot, or open the deep link, within 10 min.

    Admins only: a linked chat can execute signals and stop the engine. The token carries the
    user's id, so the bot ties the chat to this account and drops it when the account is
    disabled or demoted (T0-1)."""
    from app.config import get_settings

    token = secrets.token_urlsafe(16)
    await redis.set(f"telegram:link:{token}", str(user.id), ex=TELEGRAM_TOKEN_TTL)
    bot = get_settings().telegram_bot_username
    return {
        "token": token,
        "expires_in": TELEGRAM_TOKEN_TTL,
        "url": f"https://t.me/{bot}?start={token}" if bot else None,
    }


@router.get("/telegram/links")
async def list_telegram_links(session: Session, _: AdminUser) -> list[dict[str, Any]]:
    rows = await session.scalars(select(TelegramLink).order_by(TelegramLink.linked_at))
    return [
        {
            "chat_id": r.chat_id,
            "username": r.username,
            "language": r.language,
            "active": r.active,
            "linked_at": as_utc(r.linked_at).isoformat(),
        }
        for r in rows
    ]
