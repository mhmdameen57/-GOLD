"""The broker account in use: the row saved from the admin page (app.models.broker), or .env until
one is saved.

Both MT5 processes — the price feed (app.data.live) and the execution worker — read it at every
(re)connection and watch VERSION_KEY. A save from the admin page bumps the version; they then
reconnect with the new account, without a container restart (wait_for_change).

The passwords are decrypted here, in the processes that log in, and nowhere else: the API only
says whether each one is set.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.security import TokenError, decrypt_text, encrypt_text
from app.models.broker import BrokerSettings
from app.risk.prop import PropRules

log = structlog.get_logger()

VERSION_KEY = "broker:version"  # bumped on every save: the MT5 processes reconnect
FEED_ERROR_KEY = "mt5:feed_error"  # the price feed's last connection error, for the admin page
FEED_ERROR_TTL = 600
WATCH_INTERVAL = 5.0  # s between two looks at VERSION_KEY
PURPOSE = "broker"  # the encryption key's purpose (app.core.security.encrypt_text)


@dataclass(frozen=True)
class BrokerProfile:
    source: Literal["database", "env"]
    login: int | None
    server: str
    symbol: str
    # Empty = the password saved in the terminal (attach to the account it is logged in to).
    password: str = field(repr=False)
    trading_password: str = field(repr=False)
    utc_offset: float | None
    prop: PropRules

    @property
    def configured(self) -> bool:
        return bool(self.login and self.server)

    @property
    def label(self) -> str:
        return f"{self.login}@{self.server}"


def env_profile(s: Settings | None = None) -> BrokerProfile:
    s = s or get_settings()
    return BrokerProfile(
        source="env",
        login=s.mt5_login,
        server=s.mt5_server,
        symbol=s.mt5_symbol,
        password=s.mt5_password,
        trading_password=s.mt5_trading_password,
        utc_offset=s.mt5_server_utc_offset,
        prop=PropRules(
            initial_balance=Decimal(str(s.prop_initial_balance)),
            max_daily_loss=Decimal(str(s.prop_max_daily_loss)),
            max_total_loss=Decimal(str(s.prop_max_total_loss)),
            buffer_percent=Decimal(str(s.prop_buffer_percent)),
            consistency_percent=Decimal(str(s.prop_consistency_percent)),
            consistency_min_day_profit=Decimal(str(s.prop_consistency_min_day_profit)),
            profit_target=Decimal(str(s.prop_profit_target)),
            min_trading_days=s.prop_min_trading_days,
        ),
    )


def seal(value: str) -> bytes | None:
    """A password as stored (None = none: attach to the terminal's saved login)."""
    return encrypt_text(value, PURPOSE) if value else None


def unseal(blob: bytes | None, what: str) -> str:
    if not blob:
        return ""
    try:
        return decrypt_text(blob, PURPOSE)
    except TokenError:
        # SECRET_KEY changed since the save: log in without it (attach) rather than crash, and
        # say so; saving the account again from the admin page fixes it.
        log.error("broker_password_unreadable", which=what)
        return ""


def row_profile(row: BrokerSettings) -> BrokerProfile:
    return BrokerProfile(
        source="database",
        login=int(row.login),
        server=row.server,
        symbol=row.symbol,
        password=unseal(row.password_enc, "password"),
        trading_password=unseal(row.trading_password_enc, "trading_password"),
        utc_offset=row.server_utc_offset,
        prop=PropRules(
            initial_balance=Decimal(str(row.prop_initial_balance)),
            max_daily_loss=Decimal(str(row.prop_max_daily_loss)),
            max_total_loss=Decimal(str(row.prop_max_total_loss)),
            buffer_percent=Decimal(str(row.prop_buffer_percent)),
            consistency_percent=Decimal(str(row.prop_consistency_percent)),
            consistency_min_day_profit=Decimal(str(row.prop_consistency_min_day_profit)),
            profit_target=Decimal(str(row.prop_profit_target)),
            min_trading_days=int(row.prop_min_trading_days),
        ),
    )


async def load_profile(session: AsyncSession) -> BrokerProfile:
    # Fresh from the database: a row just saved in this session has server-set columns expired,
    # and reading one lazily is not possible in async code.
    row = await session.get(BrokerSettings, 1, populate_existing=True)
    return row_profile(row) if row is not None else env_profile()


def prop_to_dict(rules: PropRules) -> dict[str, Any]:
    return {
        "initial_balance": float(rules.initial_balance),
        "max_daily_loss": float(rules.max_daily_loss),
        "max_total_loss": float(rules.max_total_loss),
        "buffer_percent": float(rules.buffer_percent),
        "profit_target": float(rules.profit_target),
        "min_trading_days": rules.min_trading_days,
        "consistency_percent": float(rules.consistency_percent),
        "consistency_min_day_profit": float(rules.consistency_min_day_profit),
    }


# --- Change notification ------------------------------------------------------------------------


async def profile_version(redis: Redis) -> str:
    try:
        raw = await redis.get(VERSION_KEY)
    except RedisError:
        return ""
    return raw.decode() if isinstance(raw, bytes) else str(raw or "0")


async def bump_version(redis: Redis) -> None:
    await redis.incr(VERSION_KEY)


async def wait_for_change(redis: Redis, version: str, every: float = WATCH_INTERVAL) -> None:
    """Returns once the account was saved again (VERSION_KEY differs from `version`). A Redis
    outage is waited out: the account cannot be saved without Redis either."""
    while True:
        await asyncio.sleep(every)
        current = await profile_version(redis)
        if not current:
            continue
        if not version:  # Redis was down when the connection started: this is the baseline
            version = current
        elif current != version:
            return


async def set_feed_error(redis: Redis, message: str | None) -> None:
    """The price feed's connection error for the admin page (None clears it). Best effort."""
    with contextlib.suppress(RedisError, OSError):
        if message:
            await redis.set(FEED_ERROR_KEY, message[:500], ex=FEED_ERROR_TTL)
        else:
            await redis.delete(FEED_ERROR_KEY)


__all__ = [
    "FEED_ERROR_KEY",
    "VERSION_KEY",
    "BrokerProfile",
    "bump_version",
    "env_profile",
    "load_profile",
    "profile_version",
    "prop_to_dict",
    "row_profile",
    "seal",
    "set_feed_error",
    "unseal",
    "wait_for_change",
]
