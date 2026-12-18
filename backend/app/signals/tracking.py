"""Maintenance on every M1 close: expire stale signals (P3-T10), advance virtual outcomes, and
check strategy health. `now` is the event time (candle close) so a replay behaves like live."""

from datetime import datetime
from typing import Any

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.costs import CostModel
from app.core.audit import audit
from app.core.events import publish
from app.data.repository import load_candles
from app.data.types import TF_DELTA, as_utc
from app.models.signals import Signal
from app.risk.profit_lock import ProfitLock
from app.signals.account import PAPER_STATUSES
from app.signals.config import load_configs, load_settings, settings_lock
from app.signals.health import rolling_health
from app.signals.lifecycle import check_transition
from app.signals.outcomes import OutcomeState, Resolution, step
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY
from app.strategies.rules import live_rules

log = structlog.get_logger()
_COSTS = CostModel()
UNHEALTHY_KEY = "health:unhealthy:{strategy}"


async def expire_signals(session: AsyncSession, redis: Redis, now: datetime) -> int:
    rows = (
        await session.scalars(
            select(Signal).where(Signal.status == "active", Signal.valid_until <= now)
        )
    ).all()
    for s in rows:
        check_transition(s.status, "expired")
        s.status = "expired"
        await audit(
            session,
            actor="system:expiry",
            action="signal.expired",
            entity="signal",
            entity_id=str(s.id),
        )
    await session.commit()
    for s in rows:
        await session.refresh(s)
        await publish(redis, "signals", "signal.updated", signal_to_dict(s))
    return len(rows)


def fix_exit_rules(state: OutcomeState, strategy: str, rules: dict[str, Any] | None = None) -> None:
    """The strategy's exits, fixed when the paper trade opens, as a live trade's are (S0-1):
    its exit mode, the part closed at TP1, its time stop before TP1 and whether the rest trails
    after TP1 (app.signals.outcomes). `rules`: its live rules (None = as in its code)."""
    cls = REGISTRY.get(strategy)
    if cls is None:
        return
    r = rules or live_rules(cls)
    bars = r["time_stop_bars"]
    state.time_stop_minutes = (
        TF_DELTA[cls.timeframe].total_seconds() / 60 * int(bars) if bars else None
    )
    # As live: the rest trails only after a partial at TP1.
    state.trail = bool(r["trail_after_tp1"]) and r["exit_mode"] == "partial"
    state.exit_mode = r["exit_mode"] if r["exit_mode"] in ("tp1", "tp2") else "partial"
    state.partial = float(r["partial_fraction"])


async def advance(
    session: AsyncSession,
    symbol: str,
    state: OutcomeState,
    *,
    direction: str,
    stop_loss: float,
    take_profits: list[float],
    signal_close: datetime,
    now: datetime,
    lock: ProfitLock | None = None,
) -> tuple[bool, Resolution | None]:
    """Feed the M1 candles closed since `state` last moved; (any candle fed, resolution)."""
    start = datetime.fromisoformat(state.last_time) if state.last_time else None
    first = start + TF_DELTA["M1"] if start else signal_close
    candles = await load_candles(session, symbol, "M1", first, now)
    if not candles:
        return False, None
    spreads = _COSTS.spreads(pd.DatetimeIndex([c.time for c in candles])).tolist()
    for c, spread in zip(candles, spreads, strict=True):
        resolution = step(
            state,
            direction=direction,
            stop_loss=stop_loss,
            take_profits=take_profits,
            signal_close=signal_close,
            candle_time=c.time,
            o=c.open,
            h=c.high,
            lo=c.low,
            c=c.close,
            spread=float(spread),
            lock=lock,
        )
        if resolution:
            return True, resolution
    return True, None


async def update_outcomes(
    session: AsyncSession, redis: Redis, symbol: str, now: datetime
) -> list[str]:
    """Advance every pending paper trade with the M1 candles closed up to `now`."""
    pending = (
        await session.scalars(
            select(Signal).where(Signal.outcome == "pending", Signal.status.in_(PAPER_STATUSES))
        )
    ).all()
    resolved_strategies: list[str] = []
    settings = await load_settings(session)
    configs = await load_configs(session) if pending else {}
    for s in pending:
        state = OutcomeState.from_dict(s.outcome_state)
        if state.entry is None:  # the rules are fixed when the trade opens, like a live one
            cls = REGISTRY.get(s.strategy)
            lock = settings_lock(settings, cls)
            state.lock = lock.to_dict() if lock else None
            cfg = configs.get(s.strategy)
            rules = live_rules(cls, cfg.rules) if cls is not None and cfg is not None else None
            fix_exit_rules(state, s.strategy, rules)
        fed, resolution = await advance(
            session,
            symbol,
            state,
            direction=s.direction,
            stop_loss=float(s.stop_loss),
            take_profits=[float(x) for x in s.take_profits["values"]],
            signal_close=as_utc(s.candle_time) + TF_DELTA[s.timeframe],  # type: ignore[index]
            now=now,
            lock=ProfitLock.from_dict(state.lock),
        )
        if not fed:
            continue
        s.outcome_state = state.to_dict()
        if resolution:
            s.outcome, s.result_r = resolution.outcome, resolution.result_r
            s.outcome_at = datetime.fromisoformat(state.last_time) if state.last_time else now
            await audit(
                session,
                actor="system:outcomes",
                action="signal.outcome",
                entity="signal",
                entity_id=str(s.id),
                reason=resolution.outcome,
                payload={"result_r": resolution.result_r, "exits": state.exits},
            )
            resolved_strategies.append(s.strategy)
    await session.commit()
    for s in pending:
        if s.outcome != "pending":
            await publish(redis, "signals", "signal.updated", signal_to_dict(s))
    for name in dict.fromkeys(resolved_strategies):
        await check_health(session, redis, name)
    return resolved_strategies


async def check_health(session: AsyncSession, redis: Redis, strategy: str) -> None:
    settings = await load_settings(session)
    results = (
        await session.scalars(
            select(Signal.result_r)
            .where(
                Signal.strategy == strategy,
                Signal.status.in_(PAPER_STATUSES),
                Signal.outcome.not_in(("pending", "none")),
                Signal.result_r.is_not(None),
            )
            .order_by(Signal.outcome_at.desc())
            .limit(settings.health_window)
        )
    ).all()
    values = [float(r) for r in results if r is not None]
    health = rolling_health(
        list(reversed(values)), settings.health_window, settings.health_min_profit_factor
    )
    key = UNHEALTHY_KEY.format(strategy=strategy)
    was_unhealthy = bool(await redis.exists(key))
    if health.healthy == (not was_unhealthy):
        return  # no transition
    if not health.healthy:
        await redis.set(key, "1")
        config = (await load_configs(session)).get(strategy)
        if config is not None and config.execution_enabled:
            config.execution_enabled = False
            config.disabled_reason = "HEALTH_PF"
        await audit(
            session,
            actor="system:health",
            action="strategy.unhealthy",
            entity="strategy",
            entity_id=strategy,
            reason="HEALTH_PF",
            payload={"profit_factor": health.profit_factor, "window": health.samples},
        )
        await session.commit()
        await publish(
            redis,
            "system",
            "strategy.unhealthy",
            {
                "strategy": strategy,
                "profit_factor": health.profit_factor,
                "window": health.samples,
                "min_profit_factor": settings.health_min_profit_factor,
            },
        )
    else:
        await redis.delete(key)
        await audit(
            session,
            actor="system:health",
            action="strategy.recovered",
            entity="strategy",
            entity_id=strategy,
            payload={"profit_factor": health.profit_factor},
        )
        await session.commit()
        await publish(
            redis,
            "system",
            "strategy.recovered",
            {"strategy": strategy, "profit_factor": health.profit_factor},
        )
