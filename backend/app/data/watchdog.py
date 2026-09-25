"""Price feed watchdog (P1-T10).

The live feed (P1-T05) writes the last tick time to `market:last_tick:<SYMBOL>`. Every 30 s this
job checks it: during market hours, no tick for > 120 s ⇒ set `system:data_stale` (the signal
engine refuses to trade on stale data) and publish one `data.stale` alert; the first fresh tick
publishes `data.recovered`. Market closures are never reported as stale.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from redis.asyncio import Redis

from app.data.market_hours import is_market_open

log = structlog.get_logger()

STALE_AFTER = timedelta(seconds=120)
STALE_FLAG = "system:data_stale"
ALERT_CHANNEL = "system.alerts"


def last_tick_key(symbol: str) -> str:
    return f"market:last_tick:{symbol}"


@dataclass(frozen=True)
class Decision:
    stale: bool
    transition: Literal["stale", "recovered"] | None


def evaluate(last_tick: datetime | None, now: datetime, currently_stale: bool) -> Decision:
    # Closed, or opened less than STALE_AFTER ago (first ticks can lag): never stale.
    if not is_market_open(now) or not is_market_open(now - STALE_AFTER):
        stale = False
    else:
        stale = last_tick is None or now - last_tick > STALE_AFTER
    if stale and not currently_stale:
        return Decision(True, "stale")
    if not stale and currently_stale:
        return Decision(False, "recovered")
    return Decision(stale, None)


async def run_watchdog(
    redis: Redis, symbol: str = "XAUUSD", now: datetime | None = None
) -> Decision:
    now = now or datetime.now(UTC)
    raw = await redis.get(last_tick_key(symbol))
    last_tick = datetime.fromtimestamp(float(raw), UTC) if raw else None
    currently_stale = bool(await redis.exists(STALE_FLAG))

    decision = evaluate(last_tick, now, currently_stale)
    if decision.transition == "stale":
        await redis.set(STALE_FLAG, now.isoformat())
    elif decision.transition == "recovered":
        await redis.delete(STALE_FLAG)
    if decision.transition:
        payload = {
            "type": f"data.{decision.transition}",
            "symbol": symbol,
            "last_tick": last_tick.isoformat() if last_tick else None,
            "at": now.isoformat(),
        }
        await redis.publish(ALERT_CHANNEL, json.dumps(payload))
        log.warning("data_watchdog", **payload)
    return decision
