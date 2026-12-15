"""The broker account, set from the admin page (admin role only).

    GET  /admin/broker           the account in use (no secret values), where it comes from
                                 (database | env) and what the price feed and the execution
                                 worker are connected to
    PUT  /admin/broker           save the account and the funded-account rules
    POST /admin/broker/reset     forget the saved account: .env applies again
    GET  /admin/terminal/auth    for nginx only (auth_request): an administrator may open the
                                 terminal's web desktop at /mt5-terminal/; the answer carries
                                 its login in a header that nginx passes on and never returns

Changing the account decides where orders go, so a save or a reset needs the administrator's
password again (and the 2FA code when it is on), counts against the login limiter, and is
audited without any secret. The price feed and the execution worker notice the save
(app.broker_settings.VERSION_KEY) and reconnect on the new account by themselves.

A password field left out keeps the stored one — unless the login or the server changed: a
password belongs to its account and is never carried over to another. An empty string clears
it, and the processes then use the login saved in the terminal (attach mode).
"""

import base64
import json
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, field_validator
from redis.exceptions import RedisError

from app.api.deps import AdminUser, RedisDep, Session, actor
from app.api.v1.auth import LoginLimiter, _check_second_factor, _ip
from app.api.v1.execution import broker_status
from app.broker_settings import (
    FEED_ERROR_KEY,
    bump_version,
    load_profile,
    prop_to_dict,
    seal,
)
from app.config import get_settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.events import publish
from app.core.security import verify_password
from app.data.types import as_utc
from app.models.broker import BrokerSettings
from app.models.user import User

router = APIRouter(tags=["admin"])

TERMINAL_PATH = "/mt5-terminal/"
TERMINAL_AUTH_HEADER = "X-Terminal-Authorization"
SYMBOL_PATTERN = r"^[A-Za-z0-9._#+\-]{1,32}$"

Money = Annotated[float, Field(ge=0, le=1e12)]


class PropIn(BaseModel):
    initial_balance: Money = 0
    max_daily_loss: Money = 0
    max_total_loss: Money = 0
    buffer_percent: float = Field(default=20, ge=0, le=90)
    profit_target: Money = 0
    min_trading_days: int = Field(default=0, ge=0, le=365)
    consistency_percent: float = Field(default=0, ge=0, le=100)
    consistency_min_day_profit: Money = 0


class Confirm(BaseModel):
    """The administrator's own password (and 2FA code when on), asked again for this change."""

    current_password: str = Field(min_length=1, max_length=256)
    code: str | None = Field(default=None, max_length=32)


class BrokerIn(Confirm):
    login: int = Field(gt=0, lt=10**12)
    server: str = Field(min_length=1, max_length=128)
    symbol: str = Field(default="XAUUSD", pattern=SYMBOL_PATTERN)
    server_utc_offset: float | None = Field(default=None, ge=-12, le=14)
    # None = keep the stored one (same account only), "" = clear it (attach mode)
    password: str | None = Field(default=None, max_length=256)
    trading_password: str | None = Field(default=None, max_length=256)
    prop: PropIn = PropIn()

    @field_validator("server")
    @classmethod
    def _server(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c in v for c in "\r\n\t"):
            raise ValueError("invalid server name")
        return v


async def _confirm(request: Request, redis: RedisDep, user: User, body: Confirm) -> None:
    """Step-up: the password again, and the second factor when it is on. Failures count against
    the same limiter as the login form (a stolen session cannot guess the password here)."""
    limiter = LoginLimiter(redis, _ip(request), user.email)
    await limiter.check()
    ok, _ = verify_password(user.password_hash, body.current_password)
    if not ok:
        await limiter.fail()
        raise AppError("INVALID_PASSWORD", "Wrong password", 422)
    if user.two_factor_enabled and (
        not body.code or _check_second_factor(user, body.code.strip()) is None
    ):
        await limiter.fail()
        raise AppError("INVALID_CODE", "Wrong verification code", 422)
    await limiter.succeed()


async def _status(redis: RedisDep) -> dict[str, Any]:
    from app.data.sources.mt5 import ACCOUNT_KEY

    feed: dict[str, Any] = {"account": None, "error": None}
    try:
        raw = await redis.get(ACCOUNT_KEY)
        feed["account"] = json.loads(raw) if raw else None
        error = await redis.get(FEED_ERROR_KEY)
        feed["error"] = error.decode() if isinstance(error, bytes) else error
    except (RedisError, OSError):
        pass
    execution = await broker_status(redis)
    return {
        "feed": feed,
        "execution": {
            k: execution.get(k)
            for k in (
                "connected",
                "fresh",
                "ready",
                "account",
                "currency",
                "balance",
                "equity",
                "demo",
                "hedging",
                "trade_allowed",
                "error",
                "at",
            )
        },
    }


async def _view(session: Session, redis: RedisDep) -> dict[str, Any]:
    s = get_settings()
    profile = await load_profile(session)  # also refreshes the row in this session
    row = await session.get(BrokerSettings, 1)
    return {
        "source": profile.source,
        "login": profile.login,
        "server": profile.server or None,
        "symbol": profile.symbol,
        "server_utc_offset": profile.utc_offset,
        "password_set": bool(profile.password),
        "trading_password_set": bool(profile.trading_password),
        "prop": prop_to_dict(profile.prop),
        "updated_at": as_utc(row.updated_at).isoformat() if row and row.updated_at else None,
        "updated_by": row.updated_by if row else None,
        "allow_live": s.execution_allow_live,  # .env only
        # nginx serves the desktop; the API only needs its password (MT5_BRIDGE is set for the
        # live and execution containers alone, so it cannot tell here whether mt5 runs).
        "terminal": {"available": bool(s.mt5_web_password), "path": TERMINAL_PATH},
        "status": await _status(redis),
    }


@router.get("/admin/broker")
async def get_broker(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    return await _view(session, redis)


def _dec(value: float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _password_change(new: str | None, stored: bytes | None, same_account: bool) -> str:
    if new is None:
        return "kept" if stored and same_account else ("dropped" if stored else "none")
    return "set" if new else "cleared"


@router.put("/admin/broker")
async def put_broker(
    body: BrokerIn, request: Request, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    await _confirm(request, redis, user, body)
    row = await session.get(BrokerSettings, 1)
    same_account = row is not None and row.login == body.login and row.server == body.server
    changes = {
        "password": _password_change(
            body.password, row.password_enc if row else None, same_account
        ),
        "trading_password": _password_change(
            body.trading_password, row.trading_password_enc if row else None, same_account
        ),
    }
    if row is None:
        row = BrokerSettings(id=1, login=body.login, server=body.server)
        session.add(row)
    previous = f"{row.login}@{row.server}" if row.login else None
    # A password left out stays only on the same account; a new account starts without one.
    if body.password is not None:
        row.password_enc = seal(body.password)
    elif not same_account:
        row.password_enc = None
    if body.trading_password is not None:
        row.trading_password_enc = seal(body.trading_password)
    elif not same_account:
        row.trading_password_enc = None
    row.login, row.server, row.symbol = body.login, body.server, body.symbol
    row.server_utc_offset = body.server_utc_offset
    p = body.prop
    row.prop_initial_balance = _dec(p.initial_balance)
    row.prop_max_daily_loss = _dec(p.max_daily_loss)
    row.prop_max_total_loss = _dec(p.max_total_loss)
    row.prop_buffer_percent = _dec(p.buffer_percent)
    row.prop_profit_target = _dec(p.profit_target)
    row.prop_min_trading_days = p.min_trading_days
    row.prop_consistency_percent = _dec(p.consistency_percent)
    row.prop_consistency_min_day_profit = _dec(p.consistency_min_day_profit)
    row.updated_by = user.email
    account = f"{body.login}@{body.server}"
    await audit(
        session,
        actor=actor(user),
        action="broker.updated",
        entity="broker",
        entity_id=account,
        payload={
            "previous": previous if previous != account else None,
            "account": account,
            "symbol": body.symbol,
            "server_utc_offset": body.server_utc_offset,
            "prop": p.model_dump(),
            **changes,  # set | kept | cleared | dropped | none — never the values
        },
    )
    await session.commit()
    await _announce(redis, account)
    return await _view(session, redis)


@router.post("/admin/broker/reset")
async def reset_broker(
    body: Confirm, request: Request, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    await _confirm(request, redis, user, body)
    row = await session.get(BrokerSettings, 1)
    if row is not None:
        previous = f"{row.login}@{row.server}"
        await session.delete(row)
        await audit(
            session,
            actor=actor(user),
            action="broker.reset",
            entity="broker",
            entity_id=previous,
            payload={"previous": previous},
        )
        await session.commit()
        await _announce(redis, None)
    return await _view(session, redis)


async def _announce(redis: RedisDep, account: str | None) -> None:
    """The MT5 processes reconnect on the saved account; the change also reaches the alerts."""
    try:
        await bump_version(redis)
        await publish(redis, "system", "broker.updated", {"account": account})
    except (RedisError, OSError) as exc:
        # Saved, but the processes will not notice before their next reconnection.
        raise AppError(
            "UNAVAILABLE",
            "Saved, but the services could not be told; restart live and execution",
            503,
        ) from exc


@router.get("/admin/terminal/auth", include_in_schema=False)
async def terminal_auth(_: AdminUser) -> Response:
    """nginx `auth_request` for /mt5-terminal/: 204 for an administrator, with the web desktop's
    login in a header nginx forwards to the container and never sends to the browser."""
    s = get_settings()
    if not s.mt5_web_password:
        raise AppError("NOT_FOUND", "The terminal's web desktop is not configured", 404)
    token = base64.b64encode(f"{s.mt5_web_user}:{s.mt5_web_password}".encode()).decode()
    return Response(status_code=204, headers={TERMINAL_AUTH_HEADER: f"Basic {token}"})
