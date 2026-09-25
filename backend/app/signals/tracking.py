"""Maintenance on every M1 close: expire stale signals (P3-T10), advance virtual outcomes, and
check strategy health. `now` is the event time (candle close) so a replay behaves like live."""

from datetime import datetime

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
from app.signals.account import PAPER_STATUSES
from app.signals.config import load_configs, load_settings
from app.signals.health import rolling_health
from app.signals.lifecycle import check_transition
from app.signals.outcomes import OutcomeState, step
from app.signals.serialize import signal_to_dict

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
    for s in pending:
        signal_close = as_utc(s.candle_time) + TF_DELTA[s.timeframe]  # type: ignore[index]
        state = OutcomeState.from_dict(s.outcome_state)
        start = datetime.fromisoformat(state.last_time) if state.last_time else None
        first = start + TF_DELTA["M1"] if start else signal_close
        candles = await load_candles(session, symbol, "M1", first, now)
        resolution = None
        spreads: list[float] = (
            _COSTS.spreads(pd.DatetimeIndex([c.time for c in candles])).tolist() if candles else []
        )
        for c, spread in zip(candles, spreads, strict=True):
            resolution = step(
                state,
                direction=s.direction,
                stop_loss=float(s.stop_loss),
                take_profits=[float(x) for x in s.take_profits["values"]],
                signal_close=signal_close,
                candle_time=c.time,
                o=c.open,
                h=c.high,
                lo=c.low,
                c=c.close,
                spread=float(spread),
            )
            if resolution:
                break
        if not candles:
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
