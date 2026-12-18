"""Execution service (P5-T04): turn an approved signal into one broker order, safely.

Checks, in this order — the first failure refuses the order and is audited with its code:
  KILL_SWITCH → EXECUTION_DISABLED (mode) → NOT_ELIGIBLE (auto only) → SIGNAL_NOT_ACTIVE /
  SIGNAL_EXPIRED → BROKER_DISCONNECTED → LIVE_NOT_ALLOWED (demo only unless configured) →
  TRADE_DISABLED → ACCOUNT_NETTING (hedging accounts only) →
  PRICE_MOVED (entry drifted > max_deviation_r × stop distance) →
  every risk limit again on the LIVE account (daily/weekly loss, open trades, size; R:R of
  the plan, at the signal's entry) →
  the funded-account limits on the worst case, when configured (PROP_*, app.risk.prop) →
  coordination on the broker's positions, ours and by hand (CONFLICT_OPPOSITE,
  EXPOSURE_DIRECTION_CAP, app.risk.exposure)
Then one executions row is inserted — its UNIQUE signal_id makes a second request return the
first execution instead of a second order — and the order is sent with its stop loss.

A result the broker never confirmed (UNKNOWN) leaves the execution `pending`: reconciliation
(app.execution.monitor) looks for the position by its reference before anything is retried.

A LIMIT/STOP signal waiting at the broker (app.execution.pending) is placed as a resting order
instead: the checks are the same, judged at its entry instead of the quote, and the quote must
not have reached the entry yet. The execution stays `pending` until the order fills.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.audit import audit
from app.core.events import publish
from app.data.market_hours import server_date
from app.data.types import as_utc
from app.execution.base import BrokerError, BrokerExecution, OrderRequest, touched
from app.execution.modes import strategy_eligibility
from app.execution.mt5 import reference_of
from app.execution.pending import is_resting, resting_risk, trigger_of
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.exposure import check as check_exposure
from app.risk.exposure import describe as describe_conflict
from app.risk.exposure import live_book
from app.risk.kill_switch import get_state
from app.risk.limits import (
    AccountSnapshot,
    RiskDecision,
    check_signal,
    explain,
    trading_day_start,
    trading_week_start,
)
from app.risk.prop import (
    PropRules,
    PropState,
    check_new_trade,
    day_profit_cap,
    losses,
    needs_trading_day,
)
from app.risk.sizing import XAUUSD, SymbolSpec, risk_amount
from app.signals.config import (
    load_configs,
    load_rules,
    load_settings,
    risk_settings,
    settings_lock,
)
from app.signals.lifecycle import check_transition
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY

log = structlog.get_logger()

OPEN_STATUSES = ("pending", "open", "partial")
LOCK_KEY = "execution:lock"  # E8: held from the checks to the order
LOCK_TTL = 60  # s: outlives an order_send timeout; a crashed holder frees it by itself
LOCK_WAIT = 30.0  # s a second request waits before it is refused (EXECUTION_BUSY)


class ExecutionRefusedError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.details = code, message, details or {}


@dataclass
class ExecutionConfig:
    symbol: str = "XAUUSD"
    max_deviation_r: float = 0.3  # of the stop distance (P5-T04: price drift allowed)
    allow_live: bool = False  # real-money accounts refused unless explicitly allowed (P7)
    min_lot_max_risk_percent: float = 0.0  # see Settings.execution_min_lot_max_risk_percent
    live_unproven: tuple[str, ...] = ()  # owner opt-in: auto execution before proof, live too
    prop: PropRules | None = None  # funded-account loss limits (app.risk.prop)


def min_lot_decision(
    account: AccountSnapshot,
    entry: Decimal,
    stop: Decimal,
    max_percent: float,
    spec: SymbolSpec = XAUUSD,
) -> RiskDecision | None:
    """The minimum lot for an account too small for the risk budget, when the money it risks
    stays within `max_percent` of equity; None = the RISK_BELOW_MIN_LOT refusal stands."""
    equity = account.balance + account.floating
    risk = risk_amount(spec.min_lot, entry, stop, spec)
    if max_percent <= 0 or equity <= 0 or risk > equity * Decimal(str(max_percent)) / 100:
        return None
    return RiskDecision(True, None, spec.min_lot, risk)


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
        "risk_budget": (e.details or {}).get("risk_budget"),  # risk_percent of the equity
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
        # A LIMIT/STOP order waiting at the broker: its type and when it is removed.
        "resting": is_resting(e),
        "order_kind": (e.details or {}).get("kind"),
        "expires_at": (e.details or {}).get("expires_at"),
    }


async def live_snapshot(
    session: AsyncSession, broker: BrokerExecution, now: datetime
) -> tuple[AccountSnapshot, Any]:
    """The risk manager's view of the real account: balance/equity from the broker, realized
    P/L of today and this week from our closed executions, open positions we manage."""
    account = await broker.account_info()
    return await broker_snapshot(session, account.balance, account.equity, now), account


async def broker_snapshot(
    session: AsyncSession, balance: Decimal, equity: Decimal, now: datetime
) -> AccountSnapshot:
    """Broker balance/equity plus today's and this week's realized P/L of our closed executions
    and the positions we manage (also what the dashboard shows while a broker is connected)."""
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
    return AccountSnapshot(
        balance=balance,
        realized_today=today,
        realized_week=week_pnl,
        floating=equity - balance,
        open_positions=open_count,
    )


async def prop_state(broker: BrokerExecution, now: datetime) -> PropState:
    """The funded-account view: the broker's balance, equity, today's closed deals, the worst
    case of every open position and the days traded (app.risk.prop)."""
    account = await broker.account_info()
    open_risk, _ = await broker.exposure()
    days = await broker.trading_days()
    return PropState(
        balance=account.balance,
        equity=account.equity,
        closed_today=await broker.closed_pnl_since(trading_day_start(now)),
        open_risk=open_risk,
        trading_days=len(days),
        traded_today=server_date(now) in days,
    )


@asynccontextmanager
async def execution_lease(redis: Redis, wait: float = LOCK_WAIT) -> AsyncIterator[None]:
    """The Redis lease held from an execution's checks to its order (E8). The signal engine
    takes it too before it cancels a signal (CONFLICT_SIMULTANEOUS), so a cancel never lands
    between the execution's checks and its order."""
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait
    while not await redis.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL):
        if time.monotonic() > deadline:
            raise ExecutionRefusedError(
                "EXECUTION_BUSY", "another execution is still in progress; try again"
            )
        await asyncio.sleep(0.1)
    try:
        yield
    finally:
        held = await redis.get(LOCK_KEY)
        if (held.decode() if isinstance(held, bytes) else held) == token:
            await redis.delete(LOCK_KEY)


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
        self._lock = asyncio.Lock()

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
        """E8: one execution at a time, from the checks to the order. Two at once (the button
        and auto, or two workers by mistake) both passed the open-trade and loss limits before
        either was recorded, and both opened. In-process lock for this worker's tasks, and a
        Redis lease against a second worker process."""
        async with self._lock, self._lease():
            return await self._execute(signal_id, actor)

    def _lease(self) -> Any:
        return execution_lease(self.redis)

    async def _execute(self, signal_id: str, actor: str) -> Execution:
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
                opted_in = signal.strategy in self.config.live_unproven
                if (
                    settings.execution_mode != "auto"
                    or cfg is None
                    or not cfg.execution_enabled
                    or elig is None
                    or not (elig["eligible"] or (opted_in and elig["eligible_unproven"]))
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
                quote = await self.broker.quote(self.config.symbol)
                # The broker's contract, steps and account currency: lots are sized on it.
                spec = await self.broker.symbol_spec(self.config.symbol)
            except BrokerError as exc:
                raise await self._refuse(s, signal_id, actor, exc.code, exc.message) from exc
            if demo_only and not account.demo and signal.strategy not in self.config.live_unproven:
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
            if not account.hedging:
                # E5: on a netting account a second order merges into the first position (one
                # ticket, one stop), and closing "this trade" closes the others with it.
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    "ACCOUNT_NETTING",
                    "netting account: the platform manages each trade as its own position and "
                    "needs a hedging account",
                )

            buy = signal.direction == "BUY"
            price = Decimal(str(quote.ask if buy else quote.bid))
            entry, stop = Decimal(str(signal.entry)), Decimal(str(signal.stop_loss))
            stop_distance = abs(entry - stop)
            drift = abs(price - entry)
            resting = trigger_of(signal) == "broker"
            if resting:
                # Judged where it will fill; refused if the quote is already there.
                if touched(signal.direction, signal.entry_type, quote.bid, quote.ask, float(entry)):
                    raise await self._refuse(
                        s,
                        signal_id,
                        actor,
                        "PRICE_MOVED",
                        f"price {float(price)} already reached the {signal.entry_type} entry "
                        f"{float(entry)}",
                    )
                price = entry
            elif (buy and price <= stop) or (not buy and price >= stop):
                raise await self._refuse(
                    s, signal_id, actor, "PRICE_MOVED", "price is already beyond the stop"
                )
            elif drift > Decimal(str(self.config.max_deviation_r)) * stop_distance:
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    "PRICE_MOVED",
                    f"price moved {float(drift):.2f} from the entry (max "
                    f"{self.config.max_deviation_r:.0%} of the {float(stop_distance):.2f} stop)",
                )
            # R:R of the plan, as the engine judged it (the signal's risk_reward): the drift
            # allowed above already bounds the fill, and measured at the quote the spread alone
            # refuses every signal whose target sits exactly at the minimum. A partial-exit
            # strategy is judged on the blend of both targets (Strategy.signal_risk_reward):
            # recomputing on TP1 alone here refused every approved ai_scalper trade.
            tps = [Decimal(str(t)) for t in signal.take_profits.get("values", [])]
            rr = (
                Decimal(str(signal.risk_reward))
                if signal.risk_reward is not None
                else abs((tps[0] if tps else entry) - entry) / stop_distance
            )
            # The strategy's live rules as the settings page left them, fixed for this trade
            # (app.strategies.rules): a change applies to the next trade, not an open one.
            rules = await load_rules(s, signal.strategy)
            limits = risk_settings(settings, signal.strategy, rules)
            decision = check_signal(
                snapshot,
                limits,
                entry=price,
                stop=stop,
                risk_reward=rr.quantize(Decimal("0.01")),
                kill_switch=False,
                spec=spec,
            )
            min_lot = not decision.approved and decision.reason == "RISK_BELOW_MIN_LOT"
            if min_lot:
                forced = min_lot_decision(
                    snapshot, price, stop, self.config.min_lot_max_risk_percent, spec
                )
                decision = forced or decision
            if not decision.approved:
                raise await self._refuse(
                    s,
                    signal_id,
                    actor,
                    decision.reason or "RISK",
                    "live account: "
                    + explain(
                        decision.reason,
                        snapshot,
                        limits,
                        now=now,
                        entry=price,
                        stop=stop,
                        risk_reward=rr.quantize(Decimal("0.01")),
                        spec=spec,
                    ),
                )
            prop = self.config.prop
            if prop is not None and prop.enabled:
                try:
                    state = await prop_state(self.broker, now)
                except BrokerError as exc:
                    raise await self._refuse(s, signal_id, actor, exc.code, exc.message) from exc
                if state.open_risk is not None:  # resting orders may all fill: count them
                    state = replace(state, open_risk=state.open_risk + await resting_risk(s))
                if needs_trading_day(prop, state):  # target reached: only make the day count
                    lot = spec.min_lot
                    decision = RiskDecision(True, None, lot, risk_amount(lot, price, stop, spec))
                if code := check_new_trade(prop, state, decision.risk_amount):
                    loss = losses(prop, state)
                    raise await self._refuse(
                        s,
                        signal_id,
                        actor,
                        code,
                        f"funded account: daily loss {loss['daily']} of {prop.daily_cap}, total "
                        f"loss {loss['total']} of {prop.total_cap}, open risk {state.open_risk}, "
                        f"this trade {decision.risk_amount}, today's profit cap "
                        f"{day_profit_cap(prop, state)}",
                    )

            # C4: never against another position on the symbol, ours or opened by hand, and the
            # risk on one side capped — judged on the broker's own positions, under the lease.
            try:
                ours = await self.broker.positions(self.config.symbol)
                external = await self.broker.external_positions()
            except BrokerError as exc:
                raise await self._refuse(s, signal_id, actor, exc.code, exc.message) from exc
            pending = (
                await s.scalars(select(Execution).where(Execution.status == "pending"))
            ).all()
            book = live_book(ours, external, pending, self.config.symbol, spec.contract_size)
            conflict = check_exposure(
                book,
                signal.direction,
                decision.risk_amount,
                balance=min(snapshot.balance, snapshot.balance + snapshot.floating),
                max_direction_percent=get_settings().max_direction_risk_percent,
            )
            if conflict is not None:
                raise await self._refuse(
                    s, signal_id, actor, conflict.code, describe_conflict(conflict)
                )

            strategy_cls = REGISTRY.get(signal.strategy)
            exit_mode = rules["exit_mode"] if rules else "partial"
            trails = bool(rules and rules["trail_after_tp1"]) and exit_mode == "partial"
            if exit_mode in ("tp1", "tp2") and tps:  # the whole trade at one target
                tps = [tps[0] if exit_mode == "tp1" else tps[-1]]
            lock = settings_lock(settings, strategy_cls)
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
                    "min_lot_override": min_lot,  # more than risk_percent, within the opt-in
                },
            )
            await s.commit()

            request = OrderRequest(
                symbol=self.config.symbol,  # the broker's name for it (XAUUSD.e, GOLD, ...)
                side=signal.direction,  # type: ignore[arg-type]
                lots=decision.lots,
                stop_loss=stop,
                take_profit=execution.take_profit,
                reference=reference_of(signal_id),
                max_deviation=float(Decimal(str(self.config.max_deviation_r)) * stop_distance),
                kind=signal.entry_type if resting else "MARKET",  # type: ignore[arg-type]
                price=entry if resting else None,
                expires_at=as_utc(signal.valid_until) if resting else None,
            )
            # E13: the checks above took a few broker round trips; the kill switch is read
            # again right before the order goes out.
            if (await get_state(self.redis, s)).active:
                return await self._order_failed(
                    s,
                    execution,
                    signal,
                    BrokerError("KILL_SWITCH", "kill switch turned on before the order was sent"),
                )
            try:
                result = await self.broker.place_order(request)
            except BrokerError as exc:
                return await self._order_failed(s, execution, signal, exc)

            execution.ticket = result.ticket
            execution.details = {
                "order": _jsonable(result.details),
                "risk": float(stop_distance),  # the trailing distance after TP1
                "trail": trails,
                # The strategy's exits fixed at entry (app.execution.monitor)
                "exit_mode": exit_mode,
                "partial_fraction": float(rules["partial_fraction"]) if rules else 0.5,
                "time_stop_bars": rules["time_stop_bars"] if rules else None,
                # Money per lot per 1.0 of price at entry (the broker's contract and currency):
                # how the trades page turns the realized P/L into R.
                "value_per_lot": float(spec.contract_size),
                "lot_step": float(spec.lot_step),
                "min_lot": float(spec.min_lot),
                # Profit lock fixed at entry from the settings (app.execution.monitor)
                "profit_lock": lock.to_dict() if lock else None,
                # What risk_percent asked for: the lot rounds down to its step, so risk_amount
                # is usually a little less (shown to the user).
                "risk_budget": float(
                    round((snapshot.balance + snapshot.floating) * limits.risk_percent / 100, 2)
                ),
            }
            if resting:  # the monitor adopts the position when the order fills
                execution.details |= {
                    "resting": True,
                    "kind": signal.entry_type,
                    "expires_at": as_utc(signal.valid_until).isoformat(),
                }
                await audit(
                    s,
                    actor=actor,
                    action="execution.order_placed",
                    entity="signal",
                    entity_id=signal_id,
                    payload={
                        "ticket": result.ticket,
                        "kind": signal.entry_type,
                        "price": float(entry),
                        "expires_at": as_utc(signal.valid_until).isoformat(),
                    },
                )
            else:
                execution.status = "open"
                execution.fill_price = result.price
                execution.lots = execution.remaining_lots = result.lots
                # E9: the money at risk is from the real fill and volume, not the quote the
                # checks saw (slippage within max_deviation_r, a partial fill).
                execution.risk_amount = risk_amount(result.lots, result.price, stop, spec)
                execution.opened_at = datetime.now(UTC)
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
        await self._announce(execution, signal, opened=not resting)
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
                "ok": execution.status in ("open", "partial") or is_resting(execution),
                "code": execution.error_code,
                "message": execution.error_message,
                "execution": data,
            },
        )
        await publish(self.redis, "signals", "signal.updated", signal_to_dict(signal))


def _uuid(value: str) -> Any:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return uuid.UUID(int=0)


def _jsonable(d: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (v if isinstance(v, str | int | float | bool | None) else str(v)) for k, v in d.items()
    }
