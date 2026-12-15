"""Administrator overview (P4-T20): services, data freshness, users, and which keys and
accounts are connected (read-only, no secret values). Admin role only."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import func, select

from app.api.deps import AdminUser, RedisDep, Session, actor
from app.config import get_settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.events import HEARTBEAT_KEY, HEARTBEAT_TTL
from app.data.types import as_utc
from app.data.watchdog import last_tick_key
from app.models.market import CandleRow, EconomicEvent, MacroSeries, NewsItem
from app.models.signals import Signal
from app.models.user import User

router = APIRouter(tags=["admin"])

SERVICES = ("engine", "telegram", "scheduler")


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value is not None else None


async def _services(redis: RedisDep, now: datetime) -> list[dict[str, Any]]:
    try:
        await redis.ping()
    except (RedisError, OSError):
        down = [{"name": "redis", "status": "down", "last_seen": None, "note": None}]
        return down + [
            {"name": n, "status": "unknown", "last_seen": None, "note": None} for n in SERVICES
        ]
    out = [{"name": "redis", "status": "up", "last_seen": now.isoformat(), "note": None}]
    for name in SERVICES:
        raw = await redis.get(HEARTBEAT_KEY.format(service=name))
        beat = json.loads(raw) if raw else None
        fresh = beat and now - datetime.fromisoformat(beat["at"]) < timedelta(seconds=HEARTBEAT_TTL)
        out.append(
            {
                "name": name,
                "status": "up" if fresh else "down",
                "last_seen": beat["at"] if beat else None,
                "note": beat.get("note") if beat else None,
            }
        )
    return out


async def _data_sources(session: Session, redis: RedisDep, redis_up: bool) -> list[dict[str, Any]]:
    symbol = get_settings().symbol
    raw_tick = None
    if redis_up:
        try:
            raw_tick = await redis.get(last_tick_key(symbol))
        except (RedisError, OSError):
            raw_tick = None
    candles = await session.scalar(
        select(func.max(CandleRow.time)).where(
            CandleRow.symbol == symbol, CandleRow.timeframe == "M1"
        )
    )
    fred = await session.scalar(select(func.max(MacroSeries.date)))
    calendar = await session.scalar(select(func.max(EconomicEvent.updated_at)))
    news = await session.scalar(select(func.max(NewsItem.created_at)))
    return [
        {
            "name": "live_prices",
            "last_update": datetime.fromtimestamp(float(raw_tick), UTC).isoformat()
            if raw_tick
            else None,
        },
        {"name": "candles_m1", "last_update": _iso(candles)},
        {"name": "fred", "last_update": fred.isoformat() if fred else None},
        {"name": "calendar", "last_update": _iso(calendar)},
        {"name": "news", "last_update": _iso(news)},
    ]


def _user(u: User) -> dict[str, Any]:
    return {
        "id": str(u.id),
        "email": u.email,
        "role": u.role,
        "is_active": u.is_active,
        "two_factor_enabled": u.two_factor_enabled,
        "created_at": _iso(u.created_at),
        "last_login_at": _iso(u.last_login_at),
    }


async def _ai(session: Session, now: datetime) -> dict[str, Any]:
    from app.ai.client import resolve_provider, usage_summary
    from app.config import get_settings

    s = get_settings()
    return {
        **await usage_summary(session, now, s.ai_monthly_budget_usd),
        "provider": resolve_provider(s),
        "configured": resolve_provider(s) != "none",
        "features": {
            "sentiment": s.ai_sentiment_enabled,
            "explain": s.ai_explain_enabled,
            "report": s.ai_report_enabled,
            "macro_filter": s.macro_filter_enabled,
        },
    }


async def _integrations(
    session: Session, redis: RedisDep, redis_up: bool, now: datetime
) -> dict[str, Any]:
    """Which keys are set and which accounts are connected — read-only, never a secret value.
    Keys live in backend/.env on purpose. The broker account is .env's until one is saved on
    this page (app.api.v1.broker: password re-entry, audited)."""
    from urllib.parse import urlparse

    from app.ai.client import HAIKU, SONNET, resolve_provider
    from app.broker_settings import load_profile
    from app.data.sources.mt5 import ACCOUNT_KEY
    from app.models.ai import AiUsage

    s = get_settings()
    profile = await load_profile(session)
    provider = resolve_provider(s)
    if provider == "anthropic":
        fast, smart = s.ai_model_fast or HAIKU, s.ai_model_smart or SONNET
    else:
        fast = s.ai_model_fast or "llama-3.1-8b-instant"
        smart = s.ai_model_smart or fast
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        await session.execute(
            select(AiUsage.ok, func.count()).where(AiUsage.created_at >= day).group_by(AiUsage.ok)
        )
    ).all()
    account = None
    if redis_up:
        try:
            raw = await redis.get(ACCOUNT_KEY)
            account = json.loads(raw) if raw else None
        except (RedisError, OSError):
            account = None
    return {
        "ai": {
            "provider": provider,
            "host": urlparse(s.ai_base_url).hostname if provider == "openai" else None,
            "key_set": bool(s.anthropic_api_key if provider == "anthropic" else s.ai_api_key),
            "models": {"fast": fast, "smart": smart},
            "fallbacks": [m.strip() for m in s.ai_model_fallback.split(",") if m.strip()],
            "today": {
                "calls": sum(n for _, n in rows),
                "ok": sum(n for ok, n in rows if ok),
            },
        },
        "mt5": {
            "login": profile.login,
            "server": profile.server or None,
            "symbol": profile.symbol,
            "source": profile.source,  # database (set on this page) | env
            # attach: joins the account open in the terminal; login: logs in with a password
            "mode": "login" if profile.password else "attach",
            "trading_password_set": bool(profile.trading_password),
            "allow_live": s.execution_allow_live,
            "account": account,  # None when the price feed is not running
            "matches": account is not None and account.get("login") == profile.login,
        },
        "keys": {"fred": bool(s.fred_api_key), "telegram": bool(s.telegram_bot_token)},
    }


@router.get("/admin/overview")
async def overview(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    now = datetime.now(UTC)
    users = (await session.scalars(select(User).order_by(User.created_at))).all()
    since = now - timedelta(days=1)
    services = await _services(redis, now)
    redis_up = services[0]["status"] == "up"
    return {
        "generated_at": now.isoformat(),
        "services": [
            {"name": "api", "status": "up", "last_seen": now.isoformat(), "note": None},
            {"name": "database", "status": "up", "last_seen": now.isoformat(), "note": None},
            *services,
        ],
        "data_sources": await _data_sources(session, redis, redis_up),
        "signals_24h": await session.scalar(
            select(func.count()).select_from(Signal).where(Signal.created_at >= since)
        ),
        "users": [_user(u) for u in users],
        "ai": await _ai(session, now),
        "integrations": await _integrations(session, redis, redis_up, now),
        "learning": await _learning(session),
    }


async def _learning(session: Session) -> dict[str, Any] | None:
    from app.ai.learning import latest_report

    report = await latest_report(session)
    if report is None:
        return None
    return {k: report.get(k) for k in ("generated_at", "text", "suggestions")}


@router.post("/admin/learning-report")
async def run_learning_report(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    """Build the weekly learning report now (also announced on Telegram)."""
    from app.ai.learning import generate_learning_report

    report = await generate_learning_report(session, redis, datetime.now(UTC))
    return {k: report.get(k) for k in ("generated_at", "text", "suggestions")}


class UserUpdate(BaseModel):
    is_active: bool | None = None
    role: str | None = None


@router.patch("/admin/users/{user_id}")
async def update_user(
    user_id: uuid.UUID, body: UserUpdate, session: Session, admin: AdminUser
) -> dict[str, Any]:
    target = await session.get(User, user_id)
    if target is None:
        raise AppError("NOT_FOUND", "User not found", 404)
    if target.id == admin.id:
        raise AppError("SELF_CHANGE", "You cannot change your own role or status", 409)
    if body.role is not None and body.role not in ("user", "admin"):
        raise AppError("VALIDATION_ERROR", "role must be user or admin", 422)
    before = _user(target)
    if body.is_active is not None:
        target.is_active = body.is_active
    if body.role is not None:
        target.role = body.role
    after = _user(target)
    await audit(
        session,
        actor=actor(admin),
        action="user.updated",
        entity="user",
        entity_id=str(target.id),
        payload={"before": before, "after": after},
    )
    await session.commit()
    return after
