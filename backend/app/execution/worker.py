"""Execution worker (P5): the only process that sends orders. Runs on the Windows host next to
the MT5 terminal.

    uv run --extra mt5 python -m app.execution.worker

- commands   BLPOP `execution:commands` ← API "Execute" button and Telegram button:
             {"op": "execute", "signal_id", "actor"} | {"op": "close", "execution_id", "actor"}
- auto       signal.created events → executed at once when the mode is `auto` (the service
             refuses strategies that are not eligible)
- monitor    every MONITOR_INTERVAL s: partials, closes, reconciliation, kill switch
- status     `execution:status` (account, connection, trade permission) for the API/UI
Reconnects with backoff (5 s → 60 s); reconciliation runs first after every (re)connection.
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit import audit
from app.core.events import EVENT_PREFIX, heartbeat_forever, publish
from app.execution.base import BrokerError, BrokerExecution
from app.execution.monitor import Monitor
from app.execution.service import ExecutionConfig, ExecutionRefusedError, ExecutionService
from app.models.execution import Execution

log = structlog.get_logger()

COMMANDS_KEY = "execution:commands"
STATUS_KEY = "execution:status"
STATUS_TTL = 60
MONITOR_INTERVAL = 2.0


async def write_status(redis: Redis, broker: BrokerExecution, error: str | None = None) -> None:
    status: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "broker": broker.name}
    try:
        acc = await broker.account_info()
        status |= {
            "connected": True,
            "account": acc.label,
            "currency": acc.currency,
            "balance": float(acc.balance),
            "equity": float(acc.equity),
            "demo": acc.demo,
            "hedging": acc.hedging,
            "trade_allowed": acc.trade_allowed,
        }
    except BrokerError as exc:
        status |= {"connected": False, "error": error or exc.message}
    await redis.set(STATUS_KEY, json.dumps(status), ex=STATUS_TTL)


async def close_execution(
    service: ExecutionService,
    sessions: async_sessionmaker[AsyncSession],
    execution_id: str,
    actor: str,
) -> None:
    async with sessions() as s:
        e = await s.get(Execution, uuid.UUID(execution_id))
        if e is None or e.status not in ("open", "partial") or not e.ticket:
            return
        await service.broker.close(e.ticket)
        e.close_reason = "manual"
        await audit(
            s,
            actor=actor,
            action="execution.close_requested",
            entity="signal",
            entity_id=str(e.signal_id),
            payload={"ticket": e.ticket},
        )
        await s.commit()


class ExecutionWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        broker: BrokerExecution,
        config: ExecutionConfig,
    ) -> None:
        self.sessions, self.redis, self.broker = sessions, redis, broker
        self.service = ExecutionService(sessions, redis, broker, config)
        self.monitor = Monitor(self.service)

    async def handle(self, command: dict[str, Any]) -> None:
        op, actor = command.get("op"), str(command.get("actor", "unknown"))
        try:
            if op == "execute":
                await self.service.execute(str(command["signal_id"]), actor)
            elif op == "close":
                await close_execution(
                    self.service, self.sessions, str(command["execution_id"]), actor
                )
                await self.monitor.run_once()
        except ExecutionRefusedError as exc:
            log.info("execution_refused", code=exc.code, message=exc.message)
        except BrokerError as exc:
            log.error("execution_broker_error", code=exc.code, message=exc.message)
            await publish(
                self.redis, "system", "execution.failed", {"code": exc.code, "message": exc.message}
            )

    async def commands_forever(self) -> None:
        while True:
            item = await self.redis.blpop([COMMANDS_KEY], timeout=1)  # type: ignore[misc]
            if item:
                try:
                    await self.handle(json.loads(item[1]))
                except Exception:  # one bad command must not stop the worker
                    log.exception("execution_command_failed", raw=item[1])

    async def auto_forever(self) -> None:
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(f"{EVENT_PREFIX}signals")
        async for message in pubsub.listen():
            if message.get("type") != "message":
                continue
            event = json.loads(message["data"])
            data = event.get("data") or {}
            if event.get("type") == "signal.created" and data.get("status") == "active":
                await self.handle({"op": "execute", "signal_id": data["id"], "actor": "auto"})

    async def monitor_forever(self) -> None:
        while True:
            try:
                await self.monitor.run_once()
                await write_status(self.redis, self.broker)
            except BrokerError as exc:
                await write_status(self.redis, self.broker, exc.message)
                raise
            await asyncio.sleep(MONITOR_INTERVAL)

    async def run(self) -> None:
        delay = 5.0
        while True:
            try:
                account = await self.broker.connect()
                log.info("execution_connected", account=account.label, demo=account.demo)
                await self.monitor.run_once()  # reconcile before accepting anything new
                await write_status(self.redis, self.broker)
                delay = 5.0
                tasks = [
                    asyncio.create_task(self.commands_forever()),
                    asyncio.create_task(self.auto_forever()),
                    asyncio.create_task(self.monitor_forever()),
                    asyncio.create_task(heartbeat_forever(self.redis, "execution")),
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in pending:
                    t.cancel()
                for t in done:
                    t.result()
            except BrokerError as exc:
                log.error("execution_disconnected", error=exc.message, retry_in=delay)
                await self.redis.set(
                    STATUS_KEY,
                    json.dumps(
                        {
                            "connected": False,
                            "error": exc.message,
                            "at": datetime.now(UTC).isoformat(),
                        }
                    ),
                    ex=STATUS_TTL,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)


async def _main() -> int:
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.execution.mt5 import MT5Broker
    from app.redis_client import get_redis

    s = get_settings()
    if not s.mt5_login or not s.mt5_trading_password or not s.mt5_server:
        raise SystemExit(
            "Set MT5_LOGIN, MT5_SERVER and MT5_TRADING_PASSWORD (the MASTER password — the "
            "investor password cannot trade) in backend/.env"
        )
    broker = MT5Broker(
        s.mt5_login,
        s.mt5_trading_password,
        s.mt5_server,
        path=s.mt5_path,
        auto_launch=s.mt5_auto_launch,
    )
    config = ExecutionConfig(
        symbol=s.mt5_symbol,
        max_deviation_r=s.execution_max_deviation_r,
        allow_live=s.execution_allow_live,
    )
    await ExecutionWorker(get_sessionmaker(), get_redis(), broker, config).run()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
