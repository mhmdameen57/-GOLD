"""Execution worker (P5): the only process that sends orders. Runs on the Windows host next to
the MT5 terminal.

    uv run --extra mt5 python -m app.execution.worker

- commands   BLPOP `execution:commands` ← API "Execute" button and Telegram button:
             {"op": "execute", "signal_id", "actor"} | {"op": "close", "execution_id", "actor"}
             | {"op": "cancel", "execution_id", "actor"} (a resting LIMIT/STOP order)
             | {"op": "modify", "execution_id", "actor", "stop_loss"?, "take_profit"?, "tp1"?}
- auto       signal.created events → executed at once when the mode is `auto` (the service
             refuses strategies that are not eligible)
- monitor    every MONITOR_INTERVAL s: partials, closes, reconciliation, kill switch
- status     `execution:status` (account, connection, trade permission) for the API/UI
Reconnects with backoff (5 s → 60 s); reconciliation runs first after every (re)connection.
"""

import asyncio
import contextlib
import json
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.broker_settings import BrokerProfile, load_profile, profile_version, wait_for_change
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


async def write_status(
    redis: Redis,
    broker: BrokerExecution,
    error: str | None = None,
    prop: dict[str, Any] | None = None,
) -> None:
    status: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "broker": broker.name}
    if prop is not None:  # funded-account limits (app.risk.prop) for the dashboard
        status["prop"] = prop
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
            # Positions opened outside the platform: shown on the trades page, never managed.
            "external": [
                {
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "direction": p.side,
                    "lot": float(p.lots),
                    "open_price": float(p.open_price),
                    "stop_loss": float(p.stop_loss) if p.stop_loss is not None else None,
                    "take_profit": float(p.take_profit) if p.take_profit is not None else None,
                    "pnl": float(p.profit),
                    "opened_at": p.opened_at.isoformat() if p.opened_at else None,
                }
                for p in await broker.external_positions()
            ],
        }
    except BrokerError as exc:
        status |= {"connected": False, "error": error or exc.message}
    await redis.set(STATUS_KEY, json.dumps(status), ex=STATUS_TTL)


CLOSE_REASONS = frozenset({"manual", "ai_exit"})  # what a close command may record


async def close_execution(
    service: ExecutionService,
    sessions: async_sessionmaker[AsyncSession],
    execution_id: str,
    actor: str,
    reason: str = "manual",
    only_stage: int | None = None,
) -> None:
    """Close at market. `only_stage`: skip if the trade moved on meanwhile (the AI manager asks
    about a trade before TP1; by the time the command runs TP1 may have been taken)."""
    async with sessions() as s:
        e = await s.get(Execution, uuid.UUID(execution_id))
        if e is None or e.status not in ("open", "partial") or not e.ticket:
            return
        if only_stage is not None and e.stage != only_stage:
            log.info("close_skipped", execution=execution_id, stage=e.stage, actor=actor)
            return
        await service.broker.close(e.ticket)
        e.close_reason = reason if reason in CLOSE_REASONS else "manual"
        await audit(
            s,
            actor=actor,
            action="execution.close_requested",
            entity="signal",
            entity_id=str(e.signal_id),
            reason=e.close_reason,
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
        self.retry_delay = 5.0  # first wait before reconnecting; doubles up to 60 s

    async def handle(self, command: dict[str, Any]) -> None:
        op, actor = command.get("op"), str(command.get("actor", "unknown"))
        try:
            if op == "execute":
                await self.service.execute(str(command["signal_id"]), actor)
            elif op == "close":
                stage = command.get("only_stage")
                await close_execution(
                    self.service,
                    self.sessions,
                    str(command["execution_id"]),
                    actor,
                    str(command.get("reason", "manual")),
                    int(stage) if stage is not None else None,
                )
                await self.monitor.run_once()
            elif op == "cancel":  # a LIMIT/STOP order still resting at the broker
                await self.monitor.cancel(str(command["execution_id"]), actor)
            elif op == "modify":  # move the stop / targets of an open position
                levels = {
                    k: Decimal(str(command[k]))
                    for k in ("stop_loss", "take_profit", "tp1")
                    if command.get(k) is not None
                }
                await self.monitor.modify(str(command["execution_id"]), actor, **levels)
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
            try:
                event = json.loads(message["data"])
                data = event.get("data") or {}
                if event.get("type") == "signal.created" and data.get("status") == "active":
                    await self.handle({"op": "execute", "signal_id": data["id"], "actor": "auto"})
            except BrokerError:
                raise  # the connection is gone: reconnect (run)
            except Exception:  # one bad event must not stop automatic execution
                log.exception("execution_auto_failed", raw=message.get("data"))

    async def auto_catch_up(self) -> int:
        """M1-T16 (R7): signal.created is pub/sub, so a signal published while this worker was
        disconnected never reached auto_forever. In `auto` mode, every signal still active and
        valid with no execution is offered to the service as `auto` (which re-checks
        eligibility, expiry and how far the price moved). Returns how many were offered."""
        from sqlalchemy import select

        from app.models.signals import Signal
        from app.signals.config import load_settings

        now = datetime.now(UTC)
        async with self.sessions() as s:
            if (await load_settings(s)).execution_mode != "auto":
                return 0
            executed = select(Execution.signal_id)
            ids = (
                await s.scalars(
                    select(Signal.id)
                    .where(
                        Signal.status == "active",
                        Signal.valid_until > now,
                        Signal.id.not_in(executed),
                    )
                    .order_by(Signal.created_at)
                )
            ).all()
        for sid in ids:
            log.info("execution_auto_catch_up", signal=str(sid))
            await self.handle({"op": "execute", "signal_id": str(sid), "actor": "auto"})
        return len(ids)

    async def monitor_forever(self) -> None:
        while True:
            try:
                await self.monitor.run_once()
                await write_status(self.redis, self.broker, prop=self.monitor.prop_report)
            except BrokerError as exc:
                await write_status(self.redis, self.broker, exc.message)
                raise
            await asyncio.sleep(MONITOR_INTERVAL)

    async def run(self) -> None:
        delay = self.retry_delay
        while True:
            try:
                account = await self.broker.connect()
                log.info("execution_connected", account=account.label, demo=account.demo)
                self.monitor.account = account.label  # manage this account's trades only (E7)
                await self.monitor.run_once()  # reconcile before accepting anything new
                await write_status(self.redis, self.broker)
                await self.auto_catch_up()
                delay = self.retry_delay
                tasks = [
                    asyncio.create_task(self.commands_forever()),
                    asyncio.create_task(self.auto_forever()),
                    asyncio.create_task(self.monitor_forever()),
                    asyncio.create_task(heartbeat_forever(self.redis, "execution")),
                ]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                for t in done:
                    t.result()
            except BrokerError as exc:
                log.error("execution_disconnected", error=exc.message, retry_in=delay)
                await self._report_down(exc.message)
            except Exception as exc:
                # Anything else (Redis or Postgres restarting, a bug in the monitor) used to end
                # the process with a position open and nothing managing it (E10). Reconnect
                # instead: reconciliation runs first, as after any disconnection.
                log.exception("execution_worker_error", retry_in=delay)
                await self._report_down(f"{type(exc).__name__}: {exc}", alert=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _report_down(self, error: str, *, alert: bool = False) -> None:
        """Status for the dashboard, and a system alert for an unexpected error. Best effort:
        Redis may be the reason we are here."""
        try:
            status = {"connected": False, "error": error, "at": datetime.now(UTC).isoformat()}
            await self.redis.set(STATUS_KEY, json.dumps(status), ex=STATUS_TTL)
            if alert:
                await publish(self.redis, "system", "execution.worker_error", {"error": error})
        except Exception as exc:
            log.warning("execution_status_unwritable", error=repr(exc))


def build_worker(
    sessions: async_sessionmaker[AsyncSession], redis: Redis, profile: BrokerProfile
) -> ExecutionWorker:
    """The worker for one broker account (app.broker_settings): the admin page's or .env's."""
    from app.config import get_settings
    from app.execution.mt5 import MT5Broker

    s = get_settings()
    bridge = None
    if s.mt5_bridge:  # Linux: the terminal under Wine in the `mt5` container
        from app.mt5_bridge import BridgeModule

        bridge = BridgeModule(s.mt5_bridge, token=s.mt5_bridge_token)
    broker = MT5Broker(
        int(profile.login or 0),
        profile.trading_password,  # empty: the login saved in the terminal (attach)
        profile.server,
        path=s.mt5_path,
        auto_launch=s.mt5_auto_launch,
        mt5_module=bridge,
        utc_offset=profile.utc_offset,
    )
    config = ExecutionConfig(
        symbol=profile.symbol,
        max_deviation_r=s.execution_max_deviation_r,
        allow_live=s.execution_allow_live,  # .env only, on purpose
        min_lot_max_risk_percent=s.execution_min_lot_max_risk_percent,
        live_unproven=tuple(s.execution_live_unproven),
        prop=profile.prop,
    )
    if profile.prop.enabled:
        log.info(
            "prop_rules",
            initial_balance=float(profile.prop.initial_balance),
            daily_cap=float(profile.prop.daily_cap),
            total_cap=float(profile.prop.total_cap),
            consistency_percent=float(profile.prop.consistency_percent),
            min_day_profit=float(profile.prop.consistency_min_day_profit),
            profit_target=float(profile.prop.profit_target),
            min_trading_days=profile.prop.min_trading_days,
        )
    return ExecutionWorker(sessions, redis, broker, config)


async def run_accounts(sessions: async_sessionmaker[AsyncSession], redis: Redis) -> None:
    """Trade on the configured broker account; when the admin page saves another one, finish
    the order in progress, stop and start again on the new account (no container restart)."""
    delay = 5.0
    while True:
        version = await profile_version(redis)
        try:
            async with sessions() as s:
                profile = await load_profile(s)
        except Exception:
            # E10: Postgres restarting must not end the only process that manages positions.
            log.exception("execution_account_unreadable", retry_in=delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
            continue
        delay = 5.0
        if not profile.configured:
            log.warning("execution_no_account", hint="set the broker account on the admin page")
            await wait_for_change(redis, version)
            continue
        log.info("execution_account", account=profile.label, source=profile.source)
        worker = build_worker(sessions, redis, profile)
        trading = asyncio.create_task(worker.run())
        changed = asyncio.create_task(wait_for_change(redis, version))
        await asyncio.wait({trading, changed}, return_when=asyncio.FIRST_COMPLETED)
        # The service's lock is held from the checks to the order: taking it means no order is
        # half sent when the worker stops.
        async with worker.service._lock:
            for task in (trading, changed):
                task.cancel()
            await asyncio.gather(trading, changed, return_exceptions=True)
        shutdown = getattr(worker.broker, "shutdown", None)  # MT5Broker: closes the terminal link
        if shutdown is not None:
            with contextlib.suppress(Exception):  # a lost bridge must not stop the switch
                await shutdown()
        if trading.done() and not trading.cancelled() and trading.exception() is not None:
            raise trading.exception()  # type: ignore[misc]
        log.info("execution_account_changed", previous=profile.label)


async def _main() -> int:
    from app.db import get_sessionmaker
    from app.redis_client import get_redis

    await run_accounts(get_sessionmaker(), get_redis())
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
