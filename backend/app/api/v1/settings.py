"""GET/PUT /settings (P4-T24): one document for the settings page.

Risk and trading-hour fields are the engine's (one paper/broker account per deployment), so only
an administrator may change them. Display preferences belong to the user. The 2% risk cap is
enforced here (422) and again by a database CHECK. Every change is audited with before/after.
"""

from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.deps import CurrentUser, RedisDep, Session, actor
from app.api.v1.execution import broker_status
from app.core.audit import audit
from app.core.errors import AppError
from app.models.signals import EngineSettings
from app.models.user import UserSettings
from app.risk.profit_lock import PIP, LockMode, check_levels
from app.risk.sizing import MAX_RISK_PERCENT
from app.signals.config import load_settings

router = APIRouter(tags=["settings"])

SessionName = Literal["asia", "london", "new_york"]
ENGINE_FIELDS = (
    "risk_percent",
    "daily_loss_limit_percent",
    "weekly_loss_limit_percent",
    "max_open_trades",
    "min_risk_reward",
    "news_filter_minutes",
    "min_confidence",
    "account_balance",
    "allowed_sessions",
    "execution_mode",  # one broker account per deployment (P5)
    "profit_lock_mode",  # app.risk.profit_lock
    "profit_lock_trigger_pips",
    "profit_lock_pips",
    "profit_lock2_trigger_pips",  # null = no second level
    "profit_lock2_pips",
    "profit_lock_trail",
)
NULLABLE_FIELDS = ("profit_lock2_trigger_pips", "profit_lock2_pips")
USER_FIELDS = ("language", "theme", "timezone")


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    risk_percent: Decimal | None = Field(None, gt=0, le=MAX_RISK_PERCENT, decimal_places=2)
    daily_loss_limit_percent: Decimal | None = Field(None, gt=0, le=10, decimal_places=2)
    weekly_loss_limit_percent: Decimal | None = Field(None, gt=0, le=20, decimal_places=2)
    max_open_trades: int | None = Field(None, ge=1, le=10)
    min_risk_reward: Decimal | None = Field(None, ge=Decimal("0.5"), le=10, decimal_places=2)
    news_filter_minutes: int | None = Field(None, ge=0, le=240)
    min_confidence: float | None = Field(None, ge=0, le=1)
    account_balance: Decimal | None = Field(None, gt=0, le=Decimal("100000000"), decimal_places=2)
    allowed_sessions: list[SessionName] | None = Field(None, min_length=1)
    execution_mode: Literal["signals_only", "semi_auto", "auto"] | None = None
    profit_lock_mode: LockMode | None = None
    profit_lock_trigger_pips: float | None = Field(None, gt=0, le=10_000)
    profit_lock_pips: float | None = Field(None, ge=0, le=10_000)
    profit_lock2_trigger_pips: float | None = Field(None, gt=0, le=10_000)
    profit_lock2_pips: float | None = Field(None, ge=0, le=10_000)
    profit_lock_trail: bool | None = None
    language: Literal["ar", "en"] | None = None
    theme: Literal["system", "light", "dark"] | None = None
    timezone: str | None = Field(None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("unknown time zone") from exc
        return v


def _view(engine: EngineSettings, prefs: UserSettings, can_edit_risk: bool) -> dict[str, Any]:
    return {
        "risk_percent": float(engine.risk_percent),
        "daily_loss_limit_percent": float(engine.daily_loss_limit_percent),
        "weekly_loss_limit_percent": float(engine.weekly_loss_limit_percent),
        "max_open_trades": engine.max_open_trades,
        "min_risk_reward": float(engine.min_risk_reward),
        "news_filter_minutes": engine.news_filter_minutes,
        "min_confidence": engine.min_confidence,
        "account_balance": float(engine.account_balance),
        "allowed_sessions": [s for s in engine.allowed_sessions.split(",") if s],
        "execution_mode": engine.execution_mode,
        "profit_lock_mode": engine.profit_lock_mode,
        "profit_lock_trigger_pips": engine.profit_lock_trigger_pips,
        "profit_lock_pips": engine.profit_lock_pips,
        "profit_lock2_trigger_pips": engine.profit_lock2_trigger_pips,
        "profit_lock2_pips": engine.profit_lock2_pips,
        "profit_lock_trail": engine.profit_lock_trail,
        "pip_size": PIP,
        "language": prefs.language,
        "theme": prefs.theme,
        "timezone": prefs.timezone,
        "max_risk_percent": float(MAX_RISK_PERCENT),
        "can_edit_risk": can_edit_risk,
    }


async def _prefs(session: Session, user: CurrentUser) -> UserSettings:
    prefs = await session.get(UserSettings, user.id)
    if prefs is None:
        prefs = UserSettings(user_id=user.id)
        session.add(prefs)
        await session.flush()
        await session.refresh(prefs)
    return prefs


@router.get("/settings")
async def get_settings_doc(session: Session, user: CurrentUser) -> dict[str, Any]:
    engine = await load_settings(session)
    prefs = await _prefs(session, user)
    await session.commit()
    return _view(engine, prefs, user.role == "admin")


@router.put("/settings")
async def put_settings_doc(
    body: SettingsUpdate, session: Session, redis: RedisDep, user: CurrentUser
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    if any(v is None and k not in NULLABLE_FIELDS for k, v in changes.items()):
        raise AppError("VALIDATION_ERROR", "fields cannot be null", 422)
    engine = await load_settings(session)
    prefs = await _prefs(session, user)
    admin = user.role == "admin"
    before = _view(engine, prefs, admin)

    if any(k in ENGINE_FIELDS for k in changes) and not admin:
        raise AppError("FORBIDDEN", "Only an administrator can change risk settings", 403)
    if changes.get("execution_mode", "signals_only") != "signals_only":
        # Semi/auto execution needs the execution worker connected to an account that can trade.
        status = await broker_status(redis)
        if not status["ready"]:
            raise AppError(
                "EXECUTION_UNAVAILABLE",
                "No broker connection that allows trading (start the execution worker)",
                409,
                {"broker": status},
            )
    daily = changes.get("daily_loss_limit_percent", engine.daily_loss_limit_percent)
    weekly = changes.get("weekly_loss_limit_percent", engine.weekly_loss_limit_percent)
    if Decimal(str(weekly)) < Decimal(str(daily)):
        raise AppError(
            "LIMITS_INCONSISTENT", "The weekly loss limit cannot be below the daily one", 422
        )
    lock = {k: changes.get(k, getattr(engine, k)) for k in ENGINE_FIELDS if "lock" in k}
    level2 = (lock["profit_lock2_trigger_pips"], lock["profit_lock2_pips"])
    if (level2[0] is None) != (level2[1] is None):
        raise AppError("LOCK_INCONSISTENT", "Level 2 needs both its trigger and its lock", 422)
    levels = [(lock["profit_lock_trigger_pips"], lock["profit_lock_pips"])]
    problem = check_levels(levels + ([level2] if level2[0] is not None else []))
    if problem:
        raise AppError("LOCK_INCONSISTENT", problem, 422)

    for key, value in changes.items():
        if key == "allowed_sessions":
            engine.allowed_sessions = ",".join(dict.fromkeys(value))
        elif key in ENGINE_FIELDS:
            setattr(engine, key, value)
        else:
            setattr(prefs, key, value)
    after = _view(engine, prefs, admin)
    diff = {k: [before[k], after[k]] for k in after if before[k] != after[k]}
    if diff:
        await audit(
            session,
            actor=actor(user),
            action="settings.updated",
            entity="settings",
            entity_id=str(user.id),
            payload={"changes": diff},
        )
    await session.commit()
    return after
