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
                     signals with PF >= 1.3 and DD < 15 % at the configured risk): the
                     forward-test gate for strategies that cannot be backtested. An
                     AI-reviewed strategy (`needs_ai`) is proven by its track record only —
                     its backtest measures the rule setups without the model's decision
  healthy            not flagged by the rolling live profit-factor monitor
"""

from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.metrics import GATE_MAX_DRAWDOWN_PCT
from app.backtest.metrics import eligibility as backtest_eligibility
from app.models.backtest import BacktestRun
from app.models.signals import Signal, StrategyConfig
from app.signals.config import load_settings
from app.strategies import REGISTRY

MODES = ("signals_only", "semi_auto", "auto")
TRACK_RECORD_MIN_TRADES = 100
TRACK_RECORD_MIN_PF = 1.3


def _drawdown_pct(results_r: list[float], risk_percent: float) -> float:
    """Peak-to-trough drop in % of an account risking `risk_percent` per trade, compounded."""
    equity = peak = 1.0
    worst = 0.0
    for r in results_r:
        equity *= 1 + r * risk_percent / 100
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak)
    return round(worst * 100, 2)


async def track_record(
    session: AsyncSession, strategy: str, risk_percent: float = 1.0
) -> dict[str, Any]:
    """The last 100 closed paper signals: enough of them with PF >= 1.3 and a drawdown under the
    P2 gate proves a strategy that cannot be backtested (AI-reviewed setups) — the
    forward-test gate."""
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
    dd = _drawdown_pct(results[::-1], risk_percent)  # rows are newest first
    return {
        "trades": len(rows),
        "profit_factor": pf,
        "max_drawdown_pct": dd,
        "passed": len(rows) >= TRACK_RECORD_MIN_TRADES
        and pf is not None
        and pf >= TRACK_RECORD_MIN_PF
        and dd < GATE_MAX_DRAWDOWN_PCT,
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
    settings = await load_settings(session)
    record = await track_record(session, config.name, float(settings.risk_percent))
    cls = REGISTRY.get(config.name)
    # A needs_ai backtest runs the setups without the model, so it proves nothing about them.
    backtested = bool(gate and gate.get("passed")) and not (cls and cls.needs_ai)
    proven = backtested or record["passed"]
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
        # Every criterion but proof: what the owner's opt-in (EXECUTION_LIVE_UNPROVEN) needs.
        "eligible_unproven": all(c["ok"] for c in criteria if c["key"] != "proven"),
        "demo_only": demo_only,  # eligible for auto execution on demo accounts only
        "criteria": criteria,
    }
