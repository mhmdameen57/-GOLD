"""Execution service (P5-T04): turn an approved signal into one broker order, safely.

Checks, in this order — the first failure refuses the order and is audited with its code:
  KILL_SWITCH → EXECUTION_DISABLED (mode) → NOT_ELIGIBLE (auto only) → SIGNAL_NOT_ACTIVE /
  SIGNAL_EXPIRED → BROKER_DISCONNECTED → LIVE_NOT_ALLOWED (demo only unless configured) →
  TRADE_DISABLED → PRICE_MOVED (entry drifted > max_deviation_r × stop distance) →
  every risk limit again on the LIVE account (daily/weekly loss, open trades, R:R, size)
Then one executions row is inserted — its UNIQUE signal_id makes a second request return the
first execution instead of a second order — and the order is sent with its stop loss.

A result the broker never confirmed (UNKNOWN) leaves the execution `pending`: reconciliation
(app.execution.monitor) looks for the position by its reference before anything is retried.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit import audit
from app.core.events import publish
from app.data.types import as_utc
from app.execution.base import BrokerError, BrokerExecution, OrderRequest
from app.execution.modes import strategy_eligibility
from app.execution.mt5 import reference_of
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import get_state
from app.risk.limits import AccountSnapshot, check_signal, trading_day_start, trading_week_start
from app.signals.config import load_configs, load_settings, risk_settings
from app.signals.lifecycle import check_transition
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY

log = structlog.get_logger()

OPEN_STATUSES = ("pending", "open", "partial")


class ExecutionRefusedError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.details = code, message, details or {}


@dataclass
class ExecutionConfig:
    symbol: str = "XAUUSD"
    max_deviation_r: float = 0.3  # of the stop distance (P5-T04: price drift allowed)
    allow_live: bool = False  # real-money accounts refused unless explicitly allowed (P7)


def execution_to_dict(e: Execution) -> dict[str, Any]:
    def num(v: Decimal | None) -> float | None:
        return float(v) if v is not None else None

    return {
        "id": str(e.id),
        "signal_id": str(e.signal_id),
        "status": e.status,
        "stage": e.stage,
        "actor": e.actor,
        "broker": e.broker,
        "account": e.account,
        "side": e.side,
        "lots": num(e.lots),
        "remaining_lots": num(e.remaining_lots),
        "risk_amount": num(e.risk_amount),
        "requested_price": num(e.requested_price),
        "fill_price": num(e.fill_price),
        "stop_loss": num(e.stop_loss),
        "take_profit": num(e.take_profit),
        "tp1": num(e.tp1),
        "ticket": e.ticket,
        "opened_at": as_utc(e.opened_at).isoformat() if e.opened_at else None,
        "closed_at": as_utc(e.closed_at).isoformat() if e.closed_at else None,
        "close_reason": e.close_reason,
        "pnl": num(e.pnl),
        "error_code": e.error_code,
        "error_message": e.error_message,
    }


async def live_snapshot(
    session: AsyncSession, broker: BrokerExecution, now: datetime
) -> tuple[AccountSnapshot, Any]:
    """The risk manager's view of the real account: balance/equity from the broker, realized
    P/L of today and this week from our closed executions, open positions we manage."""
    account = await broker.account_info()
    day, week = trading_day_start(now), trading_week_start(now)
    rows = (
        await session.execute(select(Execution.status, Execution.pnl, Execution.closed_at))
    ).all()
    today = week_pnl = Decimal(0)
    open_count = 0
    for status, pnl, closed_at in rows:
        if status in OPEN_STATUSES:
            open_count += 1
        elif status == "closed" and pnl is not None and closed_at is not None:
            at = as_utc(closed_at)
            if at >= week:
                week_pnl += Decimal(str(pnl))
            if at >= day:
                today += Decimal(str(pnl))
    snapshot = AccountSnapshot(
        balance=account.balance,
        realized_today=today,
        realized_week=week_pnl,
        floating=account.equity - account.balance,
        open_positions=open_count,
    )
    return snapshot, account


class ExecutionService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        broker: BrokerExecution,
        config: ExecutionConfig | None = None,
    ) -> None:
        self.sessions, self.redis, self.broker = sessions, redis, broker
        self.config = config or ExecutionConfig()

    async def _refuse(
        self, session: AsyncSession, signal_id: str, actor: str, code: str, message: str
    ) -> ExecutionRefusedError:
        await audit(
            session,
            actor=actor,
            action="execution.refused",
            entity="signal",
            entity_id=signal_id,
            reason=code,
            payload={"message": message},
        )
        await session.commit()
        await publish(
            self.redis,
            "trades",
            "execution.result",
            {"signal_id": signal_id, "ok": False, "code": code, "message": message},
        )
        return ExecutionRefusedError(code, message)

    async def execute(self, signal_id: str, actor: str) -> Execution:
        now = datetime.now(UTC)
        async with self.sessions() as s:
            existing = await s.scalar(
                select(Execution).where(Execution.signal_id == _uuid(signal_id))
            )
            if existing is not None:
                return existing  # idempotent: the same signal never opens twice

            if (await get_state(self.redis, s)).active:
                raise await self._refuse(s, signal_id, actor, "KILL_SWITCH", "kill switch is on")
            settings = await load_settings(s)
            if settings.execution_mode == "signals_only":
                raise await self._refuse(
                    s, signal_id, actor, "EXECUTION_DISABLED", "execution mode is signals only"
                )
            signal = await s.get(Signal, _uuid(signal_id))
            if signal is None:
                raise await self._refuse(s, signal_id, actor, "NOT_FOUND", "unknown signal")
            demo_only = False
            if actor == "auto":
                cfg = (await load_configs(s)).get(signal.strategy)
                elig = await strategy_eligibility(s, self.redis, cfg) if cfg else None
                if (
                    settings.execution_mode != "auto"
                    or cfg is None
                    or not cfg.execution_enabled
                    or not (elig and elig["eligible"])
                ):
                    raise await self._refuse(
                        s, signal_id, actor, "NOT_ELIGIBLE", "strategy not eligible for auto"
                    )
                demo_only = bool(elig.get("demo_only"))
            if signal.status != "active":
                raise await self._refuse(
                    s, signal_id, actor, "SIGNAL_NOT_ACTIVE", f"signal is {signal.status}"
                )
            if as_utc(signal.valid_until) <= now:
                raise await self._refuse(s, signal_id, actor, "SIGNAL_EXPIRED", "signal expired")

            try:
                snapshot, account = await live_snapshot(s, self.broker, now)
                quote = await self.broker.quote(signal.symbol)
            except BrokerError as exc:
                raise await self._refuse(s, signal_id, actor, exc.code, exc.message) from exc
            if demo_only and not account.demo:
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    "NOT_ELIGIBLE",
                    "forward test: automatic execution on demo accounts only",
                )
            if not account.demo and not self.config.allow_live:
                raise await self._refuse(
                    s, signal_id, actor, "LIVE_NOT_ALLOWED", "only demo accounts in this phase"
                )
            if not account.trade_allowed:
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    "TRADE_DISABLED",
                    "the account or terminal does not allow trading (investor password? "
                    "Algo Trading off?)",
                )

            buy = signal.direction == "BUY"
            price = Decimal(str(quote.ask if buy else quote.bid))
            entry, stop = Decimal(str(signal.entry)), Decimal(str(signal.stop_loss))
            stop_distance = abs(entry - stop)
            drift = abs(price - entry)
            if (buy and price <= stop) or (not buy and price >= stop):
                raise await self._refuse(
                    s, signal_id, actor, "PRICE_MOVED", "price is already beyond the stop"
                )
            if drift > Decimal(str(self.config.max_deviation_r)) * stop_distance:
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    "PRICE_MOVED",
                    f"price moved {float(drift):.2f} from the entry (max "
                    f"{self.config.max_deviation_r:.0%} of the {float(stop_distance):.2f} stop)",
                )
            tps = [Decimal(str(t)) for t in signal.take_profits.get("values", [])]
            rr = abs((tps[0] if tps else price) - price) / abs(price - stop)
            decision = check_signal(
                snapshot,
                risk_settings(settings),
                entry=price,
                stop=stop,
                risk_reward=rr.quantize(Decimal("0.01")),
                kill_switch=False,
            )
            if not decision.approved:
                raise await self._refuse(
                    s, signal_id, actor, decision.reason or "RISK", "risk check on the live account"
                )

            strategy_cls = REGISTRY.get(signal.strategy)
            trails = bool(strategy_cls and strategy_cls.trail_after_tp1)
            execution = Execution(
                signal_id=signal.id,
                actor=actor,
                broker=self.broker.name,
                account=account.label,
                symbol=signal.symbol,
                side=signal.direction,
                status="pending",
                lots=decision.lots,
                remaining_lots=decision.lots,
                risk_amount=decision.risk_amount,
                requested_price=price,
                stop_loss=stop,
                # Trailing strategies: no fixed final target at the broker; the stop (always
                # attached) trails after TP1 (app.execution.monitor).
                take_profit=None if trails else (tps[-1] if tps else None),
                tp1=tps[0] if (len(tps) > 1 or trails) and tps else None,
            )
            s.add(execution)
            try:
                await s.flush()
            except IntegrityError:  # a concurrent request inserted it first
                await s.rollback()
                found = await s.scalar(select(Execution).where(Execution.signal_id == signal.id))
                assert found is not None  # noqa: S101
                return found
            check_transition(signal.status, "executed")
            signal.status = "executed"
            await audit(
                s,
                actor=actor,
                action="execution.requested",
                entity="signal",
                entity_id=signal_id,
                payload={
                    "lots": float(decision.lots),
                    "risk_amount": float(decision.risk_amount),
                    "price": float(price),
                    "account": account.label,
                },
            )
            await s.commit()

            request = OrderRequest(
                symbol=signal.symbol,
                side=signal.direction,  # type: ignore[arg-type]
                lots=decision.lots,
                stop_loss=stop,
                take_profit=execution.take_profit,
                reference=reference_of(signal_id),
                max_deviation=float(Decimal(str(self.config.max_deviation_r)) * stop_distance),
            )
            try:
                result = await self.broker.place_order(request)
            except BrokerError as exc:
                return await self._order_failed(s, execution, signal, exc)

            execution.status = "open"
            execution.ticket = result.ticket
            execution.fill_price = result.price
            execution.lots = execution.remaining_lots = result.lots
            execution.opened_at = datetime.now(UTC)
            execution.details = {
                "order": _jsonable(result.details),
                "risk": float(stop_distance),  # the trailing distance after TP1
                "trail": trails,
            }
            check_transition(signal.status, "open")
            signal.status = "open"
            await audit(
                s,
                actor=actor,
                action="execution.opened",
                entity="signal",
                entity_id=signal_id,
                payload={"ticket": result.ticket, "price": float(result.price)},
            )
            await s.commit()
            await s.refresh(execution)
            await s.refresh(signal)
        await self._announce(execution, signal, opened=True)
        return execution

    async def _order_failed(
        self, s: AsyncSession, execution: Execution, signal: Signal, exc: BrokerError
    ) -> Execution:
        execution.error_code, execution.error_message = exc.code, exc.message
        execution.details = {"error": _jsonable(exc.details)}
        if exc.code != "UNKNOWN":  # UNKNOWN stays pending until reconciliation decides
            execution.status = "failed"
            check_transition(signal.status, "failed")
            signal.status = "failed"
        await audit(
            s,
            actor="system:execution",
            action="execution.failed" if exc.code != "UNKNOWN" else "execution.unknown",
            entity="signal",
            entity_id=str(signal.id),
            reason=exc.code,
            payload={"message": exc.message},
        )
        await s.commit()
        await s.refresh(execution)
        await s.refresh(signal)
        await publish(
            self.redis,
            "system",
            "execution.failed",
            {"signal_id": str(signal.id), "code": exc.code, "message": exc.message},
        )
        await self._announce(execution, signal, opened=False)
        return execution

    async def _announce(self, execution: Execution, signal: Signal, *, opened: bool) -> None:
        data = execution_to_dict(execution)
        if opened:
            await publish(self.redis, "trades", "trade.opened", data)
        await publish(
            self.redis,
            "trades",
            "execution.result",
            {
                "signal_id": str(signal.id),
                "ok": execution.status in ("open", "partial"),
                "code": execution.error_code,
                "message": execution.error_message,
                "execution": data,
            },
        )
        await publish(self.redis, "signals", "signal.updated", signal_to_dict(signal))


def _uuid(value: str) -> Any:
    import uuid

    try:
        return uuid.UUID(str(value))
    except ValueError:
        return uuid.UUID(int=0)


def _jsonable(d: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (v if isinstance(v, str | int | float | bool | None) else str(v)) for k, v in d.items()
    }
