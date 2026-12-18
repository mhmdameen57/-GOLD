"""Strategy configs + engine settings, with safe defaults from the P2 decision report.

docs/reports/backtest-phase2.md: only london_breakout showed an edge out of sample, with the
walk-forward's latest parameters. trend_pullback failed the gate, the other two are not
validated yet — they are registered but disabled until a report says otherwise.
"""

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.signals import EngineSettings, StrategyConfig
from app.risk.limits import RiskSettings
from app.risk.profit_lock import ProfitLock, resolve
from app.strategies import REGISTRY
from app.strategies.base import Strategy
from app.strategies.rules import live_rules

DEFAULT_CONFIGS: dict[str, dict[str, Any]] = {
    "london_breakout": {
        "enabled": True,
        "params": {"window_start": 8, "rr1": 1.5, "max_range_atr": 1.5},
    },
    "trend_pullback": {"enabled": False, "disabled_reason": "NO_EDGE_P2"},
    # P3-T16 walk-forward: OOS PF 0.79 / 0.92 — see docs/reports/backtest-phase2.md §8.
    "sr_bounce": {"enabled": False, "disabled_reason": "NO_EDGE_P3"},
    "rsi_divergence": {"enabled": False, "disabled_reason": "NO_EDGE_P3"},
    # Research step 2 (docs/research/trading-schools.md §5): fails robustness in 2 trials.
    "daily_trend": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # Research: PF 0.77, 0/16 neighbouring settings profitable (docs/research §5).
    "sweep_reversal": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # PF 1.12 but random direction p=0.56, 3/6 years: docs/research/trading-schools.md §5
    "news_momentum": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # PF 0.58 (0.88 even without costs), 0/29 neighbours: docs/research/sweep-bos.md
    "sweep_bos": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # Research round 3: PF 0.89 / 0.84, 0 profitable neighbours (docs/research/round3-m5-m15.md)
    "ny_open_breakout": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    "squeeze_breakout": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # PF 0.81, 0/22 neighbours, ~1.0 even without costs: docs/research/ict-sweep-ifvg.md
    "ict_sweep_ifvg": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # PF 0.86, random direction p=0.92; uptrend buys no better than random uptrend buys:
    # docs/research/structure-bounce.md
    "structure_bounce": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # Time-series momentum, 3 pre-registered variants: none passes (swap eats the edge; even
    # without swap the best, B, has 9/16 positive years, random p 0.04 > 0.017). Live tracking
    # has no signal exit either. docs/reports/tsmom.md
    "tsmom": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # S1 (2026-12-16): the levels that trade live, without the model, PF 0.767 / 0.716 in the
    # two pre-registered variants, 0/22 neighbours profitable, random direction p 0.1 / 1.0.
    # Below the 0.9 written in advance (decision M0-D4): disabled.
    # docs/reports/ai-scalper-s1-2026-12-16.md
    "ai_scalper": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
    # Asian-hours drift, 2 pre-registered variants on 2008-2026: PF 0.859 / 0.875, 5/18 and
    # 8/19 years positive, 0 profitable neighbours. Buying beats a coin (p 0.0): the drift is there,
    # but smaller than the cost of a trade. docs/reports/asia-drift-2026-12-16.md
    "asia_drift": {"enabled": False, "disabled_reason": "FAILED_ROBUSTNESS"},
}


async def ensure_defaults(session: AsyncSession) -> None:
    """Create the settings row and a config row for every registered strategy (idempotent)."""
    changed = False
    if await session.get(EngineSettings, 1) is None:
        session.add(EngineSettings(id=1))
        changed = True
    existing = set((await session.scalars(select(StrategyConfig.name))).all())
    for name in REGISTRY:
        if name in existing:
            continue
        spec = DEFAULT_CONFIGS.get(name, {"enabled": False, "disabled_reason": "NOT_VALIDATED"})
        session.add(
            StrategyConfig(
                name=name,
                enabled=spec["enabled"],
                execution_enabled=False,  # auto-execution arrives with P5
                weight=1.0,
                params=spec.get("params", {}),
                disabled_reason=spec.get("disabled_reason"),
            )
        )
        changed = True
    if changed:
        await session.commit()


async def load_settings(session: AsyncSession) -> EngineSettings:
    await ensure_defaults(session)
    settings = await session.get(EngineSettings, 1)
    assert settings is not None  # noqa: S101
    return settings


async def load_configs(session: AsyncSession) -> dict[str, StrategyConfig]:
    await ensure_defaults(session)
    rows = await session.scalars(select(StrategyConfig))
    return {r.name: r for r in rows if r.name in REGISTRY}


async def load_rules(session: AsyncSession, strategy: str) -> dict[str, Any] | None:
    """The strategy's live trading rules now (app.strategies.rules); None if unknown."""
    cls = REGISTRY.get(strategy)
    if cls is None:
        return None
    config = await session.get(StrategyConfig, strategy)
    return live_rules(cls, config.rules if config else None)


def lock_levels(s: EngineSettings) -> list[tuple[float, float]]:
    """The settings' pip levels: level 1, then level 2 when set."""
    levels = [(s.profit_lock_trigger_pips, s.profit_lock_pips)]
    if s.profit_lock2_trigger_pips is not None and s.profit_lock2_pips is not None:
        levels.append((s.profit_lock2_trigger_pips, s.profit_lock2_pips))
    return levels


def settings_lock(s: EngineSettings, strategy: type[Strategy] | None) -> ProfitLock | None:
    """The profit lock a new trade of `strategy` follows under the settings page's choice."""
    return resolve(s.profit_lock_mode, lock_levels(s), s.profit_lock_trail, strategy)


def risk_settings(
    s: EngineSettings, strategy: str | None = None, rules: dict[str, Any] | None = None
) -> RiskSettings:
    """The account's limits; with `strategy`, its own minimum reward/risk applies
    (Strategy.min_risk_reward: a trailing strategy is judged on TP1) under its live `rules`."""
    min_rr = float(s.min_risk_reward)
    if strategy is not None and (cls := REGISTRY.get(strategy)) is not None:
        min_rr = cls.min_risk_reward(min_rr, rules)
    return RiskSettings(
        risk_percent=Decimal(str(s.risk_percent)),
        daily_loss_limit_percent=Decimal(str(s.daily_loss_limit_percent)),
        weekly_loss_limit_percent=Decimal(str(s.weekly_loss_limit_percent)),
        max_open_trades=s.max_open_trades,
        min_risk_reward=Decimal(str(min_rr)),
    )
