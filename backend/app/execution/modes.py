"""Execution modes and strategy eligibility (P5-T07).

signals_only  nothing is sent to the broker.
semi_auto     a person confirms each order (web button or Telegram) — any enabled strategy.
auto          signals of *eligible* strategies whose `execution_enabled` is on are sent at once.

A strategy is eligible for auto execution only when every criterion holds, each reported with
its value so the UI can show why not:
  enabled            the strategy produces signals
  not_disabled       no disabled_reason (failed research, user, health…)
  proven             its latest finished backtest passes the P2 gate (PF > 1.3, DD < 15 %,
                     >= 30 trades) OR its live track record does (last 100 closed paper
                     signals with PF >= 1.3): the forward-test gate for strategies that
                     cannot be backtested, such as AI-reviewed setups
  healthy            not flagged by the rolling live profit-factor monitor
"""

from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.metrics import eligibility as backtest_eligibility
from app.models.backtest import BacktestRun
from app.models.signals import Signal, StrategyConfig
from app.strategies import REGISTRY

MODES = ("signals_only", "semi_auto", "auto")
TRACK_RECORD_MIN_TRADES = 100
TRACK_RECORD_MIN_PF = 1.3


async def track_record(session: AsyncSession, strategy: str) -> dict[str, Any]:
    """The last 100 closed paper signals: enough of them with PF >= 1.3 proves a strategy that
    cannot be backtested (AI-reviewed setups) — the forward-test gate."""
    rows = (
        await session.scalars(
            select(Signal.result_r)
            .where(Signal.strategy == strategy, Signal.result_r.is_not(None))
            .order_by(Signal.outcome_at.desc())
            .limit(TRACK_RECORD_MIN_TRADES)
        )
    ).all()
    results = [float(r) for r in rows if r is not None]
    gains = sum(r for r in results if r > 0)
    losses = -sum(r for r in results if r <= 0)
    pf = round(gains / losses, 3) if losses > 0 else None
    return {
        "trades": len(rows),
        "profit_factor": pf,
        "passed": len(rows) >= TRACK_RECORD_MIN_TRADES
        and pf is not None
        and pf >= TRACK_RECORD_MIN_PF,
        "needed": TRACK_RECORD_MIN_TRADES,
    }


async def strategy_eligibility(
    session: AsyncSession, redis: Redis, config: StrategyConfig
) -> dict[str, Any]:
    run = await session.scalar(
        select(BacktestRun)
        .where(BacktestRun.strategy == config.name, BacktestRun.status == "done")
        .order_by(BacktestRun.finished_at.desc())
        .limit(1)
    )
    gate = backtest_eligibility(run.metrics) if run is not None and run.metrics else None
    record = await track_record(session, config.name)
    proven = bool(gate and gate.get("passed")) or record["passed"]
    cls = REGISTRY.get(config.name)
    # Not proven yet, but allowed to run its forward test with real orders on a demo account.
    demo_only = not proven and bool(cls and cls.demo_forward_test)
    try:
        unhealthy = bool(await redis.exists(f"health:unhealthy:{config.name}"))
    except RedisError:
        unhealthy = False
    criteria = [
        {"key": "enabled", "ok": config.enabled, "value": config.enabled},
        {
            "key": "not_disabled",
            "ok": config.disabled_reason is None,
            "value": config.disabled_reason,
        },
        {
            "key": "proven",  # a passing backtest OR a live track record OR a demo forward test
            "ok": proven or demo_only,
            "value": {
                "backtest": {"run_id": str(run.id), "gate": gate} if run is not None else None,
                "track_record": record,
            },
        },
        {"key": "healthy", "ok": not unhealthy, "value": not unhealthy},
    ]
    return {
        "strategy": config.name,
        "eligible": all(c["ok"] for c in criteria),
        "demo_only": demo_only,  # eligible for auto execution on demo accounts only
        "criteria": criteria,
    }
