"""Internal event bus over Redis pub/sub (BUILD_PLAN §3.3/§3.4).

Every event is published on `events:<channel>` as the exact JSON the browser receives:
    {"type": "signal.created", "channel": "signals", "ts": "…", "data": {…}}
The WebSocket endpoint forwards these untouched; the Telegram dispatcher consumes them too.
Candle closes use their own channel family so the signal engine can subscribe per timeframe.
"""

import json
from datetime import UTC, datetime
from typing import Any, Literal

from redis.asyncio import Redis

Channel = Literal["prices", "signals", "trades", "system"]
CHANNELS: tuple[Channel, ...] = ("prices", "signals", "trades", "system")
EVENT_PREFIX = "events:"

# Redis keys shared by services.
KILL_SWITCH_KEY = "system:kill_switch"
DATA_STALE_KEY = "system:data_stale"


def candle_channel(symbol: str, timeframe: str) -> str:
    return f"candles.closed.{symbol}.{timeframe}"


def event_message(channel: Channel, type_: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"type": type_, "channel": channel, "ts": datetime.now(UTC).isoformat(), "data": data}


async def publish(redis: Redis, channel: Channel, type_: str, data: dict[str, Any]) -> None:
    message = event_message(channel, type_, data)
    await redis.publish(f"{EVENT_PREFIX}{channel}", json.dumps(message, default=str))


# --- Service heartbeats (admin page, P4-T20) --------------------------------------------------

HEARTBEAT_KEY = "heartbeat:{service}"
HEARTBEAT_INTERVAL = 30.0
HEARTBEAT_TTL = 180


async def beat(redis: Redis, service: str, note: str | None = None) -> None:
    value = json.dumps({"at": datetime.now(UTC).isoformat(), "note": note})
    await redis.set(HEARTBEAT_KEY.format(service=service), value, ex=HEARTBEAT_TTL)


async def heartbeat_forever(redis: Redis, service: str, note: str | None = None) -> None:
    """Refresh the service's heartbeat until cancelled; Redis hiccups are skipped, not fatal."""
    import asyncio

    import structlog

    while True:
        try:
            await beat(redis, service, note)
        except Exception as exc:  # the service keeps running without its heartbeat
            structlog.get_logger().warning("heartbeat_failed", service=service, error=str(exc))
        await asyncio.sleep(HEARTBEAT_INTERVAL)
