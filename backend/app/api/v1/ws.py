"""WebSocket /api/v1/ws (P3-T13) — forwards bus events to the browser (BUILD_PLAN §3.3).

Client → server: {"op": "subscribe" | "unsubscribe", "channels": [...]} and {"op": "ping"}.
Server → client: the event JSON exactly as published, only for subscribed channels, plus
{"type": "pong"} replies. Nginx proxies /ws to this path. The session cookie authenticates it.
"""

import asyncio
import contextlib
import json
from typing import Any

import structlog
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from app.api.deps import redis_dep, ws_user
from app.core.events import CHANNELS, EVENT_PREFIX
from app.models.user import User

router = APIRouter()
log = structlog.get_logger()

# The broker account's orders and positions (execution.*, trade.*): what the account routes
# show admins only, so the socket does the same.
ADMIN_CHANNELS = frozenset({"trades"})


@router.websocket("/ws")
async def websocket_events(
    websocket: WebSocket,
    redis: Redis = Depends(redis_dep),
    user: User = Depends(ws_user),
) -> None:
    await websocket.accept()
    allowed = set(CHANNELS) if user.role == "admin" else set(CHANNELS) - ADMIN_CHANNELS
    subscribed: set[str] = set()
    pubsub = redis.pubsub()
    await pubsub.psubscribe(f"{EVENT_PREFIX}*")

    async def forward() -> None:
        async for message in pubsub.listen():
            if message.get("type") != "pmessage":
                continue
            channel = str(message["channel"]).removeprefix(EVENT_PREFIX)
            if channel in subscribed:
                await websocket.send_text(message["data"])

    forwarder = asyncio.create_task(forward())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg: dict[str, Any] = json.loads(raw)
            except json.JSONDecodeError:
                continue  # ignore garbage rather than dropping the connection
            op = msg.get("op")
            requested = {c for c in msg.get("channels", []) if c in allowed}
            if op == "ping":
                await websocket.send_json({"type": "pong"})
            elif op == "subscribe":
                subscribed |= requested
            elif op == "unsubscribe":
                subscribed -= requested
    except WebSocketDisconnect:
        pass
    finally:
        forwarder.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await forwarder
        await pubsub.aclose()  # type: ignore[no-untyped-call]
