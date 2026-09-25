"""Kill switch (FR-RSK-10, P3-T08).

The `system_state` row is the source of truth: every reader that has a DB session (the engine,
the API, the bot) reads it, so a Redis that was down, flushed or restored from an old snapshot
can never hide an active switch. Redis holds a best-effort copy for session-less readers.
Every change is audited and broadcast as `killswitch.changed` on the system channel.
"""

import json
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.events import KILL_SWITCH_KEY, publish
from app.data.repository import dialect_insert
from app.models.signals import SystemState

STATE_KEY = "kill_switch"
log = structlog.get_logger()


@dataclass(frozen=True)
class KillSwitchState:
    active: bool
    changed_at: str | None = None
    changed_by: str | None = None
    close_positions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def get_state(redis: Redis, session: AsyncSession | None = None) -> KillSwitchState:
    if session is not None:
        row = await session.get(SystemState, STATE_KEY)
        state = KillSwitchState(**row.value) if row is not None else KillSwitchState(active=False)
        await _cache(redis, state)
        return state
    raw = await redis.get(KILL_SWITCH_KEY)
    return KillSwitchState(**json.loads(raw)) if raw else KillSwitchState(active=False)


async def _cache(redis: Redis, state: KillSwitchState) -> bool:
    """Refresh the Redis copy; a Redis outage must not break reading or changing the switch."""
    try:
        await redis.set(KILL_SWITCH_KEY, json.dumps(state.to_dict()))
    except RedisError as exc:
        log.warning("kill_switch_cache_failed", error=str(exc))
        return False
    return True


async def is_active(redis: Redis, session: AsyncSession | None = None) -> bool:
    return (await get_state(redis, session)).active


async def set_state(
    redis: Redis, session: AsyncSession, *, active: bool, actor: str, close_positions: bool = False
) -> KillSwitchState:
    state = KillSwitchState(
        active=active,
        changed_at=datetime.now(UTC).isoformat(),
        changed_by=actor,
        close_positions=close_positions and active,
    )
    stmt = dialect_insert(session, SystemState).values(key=STATE_KEY, value=state.to_dict())
    stmt = stmt.on_conflict_do_update(index_elements=["key"], set_={"value": state.to_dict()})
    await session.execute(stmt)
    await audit(
        session,
        actor=actor,
        action="killswitch.activated" if active else "killswitch.deactivated",
        entity="system",
        entity_id=STATE_KEY,
        payload=state.to_dict(),
    )
    await session.commit()
    if await _cache(redis, state):
        with suppress(RedisError):  # the change is durable; only the live notification is lost
            await publish(redis, "system", "killswitch.changed", state.to_dict())
    return state
