"""Signal engine service: listens to candle closes and runs the pipeline in arrival order.

    python -m app.signals.worker

On every M1 close: expire signals past validity, advance virtual outcomes, check strategy health.
On every close (any timeframe): run strategies whose entry timeframe it is.
End-to-end latency (candle published → signal published) is logged for NFR-01 (< 5 s p95).
"""

import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.events import candle_channel, heartbeat_forever
from app.data.types import TF_DELTA, Timeframe
from app.risk.kill_switch import get_state
from app.signals.engine import SignalEngine
from app.signals.tracking import expire_signals, update_outcomes

log = structlog.get_logger()


class EngineWorker:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], redis: Redis, symbol: str = "XAUUSD"
    ) -> None:
        self.sessions, self.redis, self.symbol = sessions, redis, symbol
        self.engine = SignalEngine(sessions, redis, symbol)
        self.latencies_ms: list[float] = []
        self.explainer: Any = None  # ClaudeClient | None, set in run() (P6-T03)
        self.explain = True
        self._tasks: set[asyncio.Task[Any]] = set()

    async def handle(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        tf: Timeframe = payload["timeframe"]
        candle_time = datetime.fromisoformat(payload["time"])
        close = candle_time + TF_DELTA[tf]
        if tf == "M1":
            async with self.sessions() as s:
                await expire_signals(s, self.redis, close)
                await update_outcomes(s, self.redis, self.symbol, close)
        result = await self.engine.on_candle_closed(tf, candle_time)
        if result.evaluated:
            # Proof of life per timeframe for the admin page and diagnostics: which candle was
            # evaluated last, by which strategies, and what came out.
            await self.redis.set(
                f"engine:last_evaluated:{tf}",
                json.dumps(
                    {
                        "candle": candle_time.isoformat(),
                        "at": datetime.now(UTC).isoformat(),
                        "strategies": result.evaluated,
                        "signal": result.signal["status"] if result.signal else None,
                    }
                ),
                ex=86400 * 8,
            )
        if self.explain and result.signal is not None and result.signal["status"] == "active":
            # After publishing, in the background: the signal never waits for its explanation.
            from app.ai.explain import explain_signal

            task = asyncio.create_task(
                explain_signal(self.sessions, self.redis, self.explainer, result.signal)
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        if result.signal is not None and "published_at" in payload:
            latency = (time.time() - float(payload["published_at"])) * 1000
            self.latencies_ms.append(latency)
            log.info(
                "signal_latency", ms=round(latency, 1), timeframe=tf, status=result.signal["status"]
            )
        return result.signal

    async def run(self) -> None:
        async with self.sessions() as s:
            await get_state(self.redis, s)  # re-seed the kill switch into Redis from the DB
        pubsub = self.redis.pubsub()
        await pubsub.psubscribe(candle_channel(self.symbol, "*"))
        log.info("engine_worker_started", symbol=self.symbol)
        from app.ai.client import AIClient
        from app.config import get_settings

        settings = get_settings()
        self.explain = settings.ai_explain_enabled
        client = AIClient.from_settings(self.sessions, self.redis)
        if client.available:
            self.explainer = client
            self.engine.ai = client  # AI-reviewed strategies (app.ai.trader)
        heartbeat = asyncio.create_task(heartbeat_forever(self.redis, "engine"))
        self._tasks.add(heartbeat)  # keep a reference so the task is not garbage-collected
        async for message in pubsub.listen():
            if message.get("type") != "pmessage":
                continue
            try:
                await self.handle(json.loads(message["data"]))
            except Exception:  # one bad event must not stop the service
                log.exception("engine_event_failed", data=message.get("data"))


async def _main() -> int:
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.redis_client import get_redis

    await EngineWorker(get_sessionmaker(), get_redis(), get_settings().symbol).run()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
