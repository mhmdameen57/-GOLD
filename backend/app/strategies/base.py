"""Strategy interface (P2-T06).

A strategy is one module: a Params model, `prepare()` that builds causal features from candle
frames, and `evaluate()` that looks at one closed bar and may return a Vote. The backtest engine
and the live signal engine call exactly the same code (FR-BT-07).

Adding a strategy = new file + `@register` (NFR-15).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from app.data.types import Timeframe
from app.risk.profit_lock import ProfitLock

Direction = Literal["BUY", "SELL"]
EntryType = Literal["MARKET", "LIMIT", "STOP"]
# A strategy whose rest trails after TP1 must put TP1 at least this far, in R (the reviewer's
# lower bound, app.ai.trader.TP1_R): Strategy.min_risk_reward.
TRAIL_MIN_TP1_R = 0.8


@dataclass(frozen=True)
class Reason:
    """A translatable reason: the frontend renders `reason.<code>` with `params`."""

    code: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Vote:
    direction: Direction
    entry: float  # reference price (signal bar close for MARKET entries)
    stop_loss: float
    take_profits: tuple[float, ...]
    confidence: float
    reasons: tuple[Reason, ...]
    entry_type: EntryType = "MARKET"

    def __post_init__(self) -> None:
        risk = (
            self.entry - self.stop_loss if self.direction == "BUY" else self.stop_loss - self.entry
        )
        if risk <= 0:
            raise ValueError("stop loss must be on the losing side of the entry")
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be within [0, 1]")

    @property
    def risk(self) -> float:
        return abs(self.entry - self.stop_loss)

    @property
    def risk_reward(self) -> float:
        return abs(self.take_profits[0] - self.entry) / self.risk if self.take_profits else 0.0


class FeatureView:
    """Column arrays of a feature frame, for fast per-bar access in loops."""

    def __init__(self, features: pd.DataFrame) -> None:
        self.frame = features
        self.index = features.index
        self.cols: dict[str, np.ndarray[Any, Any]] = {
            c: features[c].to_numpy() for c in features.columns
        }

    def __len__(self) -> int:
        return len(self.index)


class BarContext:
    """What a strategy may see at bar i: this bar and earlier ones — never later bars."""

    __slots__ = ("i", "view")

    def __init__(self, view: FeatureView, i: int) -> None:
        self.view = view
        self.i = i

    def get(self, column: str, back: int = 0) -> Any:
        if back < 0:
            raise ValueError("cannot look ahead")
        j = self.i - back
        return self.view.cols[column][j] if j >= 0 else np.nan

    @property
    def time(self) -> pd.Timestamp:
        return self.view.index[self.i]


class Strategy(ABC):
    name: ClassVar[str]
    timeframe: ClassVar[Timeframe]  # entry timeframe
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ()
    warmup: ClassVar[int] = 200  # entry bars before the first evaluation
    # EngineConfig fields the strategy's rules require (time stop, daily guards…), applied by
    # every backtest entry point so the test always runs the strategy as specified.
    engine_overrides: ClassVar[dict[str, Any]] = {}
    needs_events: ClassVar[bool] = False  # receives frames[EVENTS_KEY] (app.data.events)
    needs_ai: ClassVar[bool] = False  # votes are proposals for app.ai.trader.review_vote
    # Live: before TP1 the model re-checks the open trade on every entry bar and may close it
    # (app.ai.trade_manager). Needs an AI provider; without one the trade is simply kept.
    ai_manage: ClassVar[bool] = False
    # May execute automatically on a DEMO account before it has a track record: the demo run is
    # its forward test (app.execution.modes). Real accounts still need the proof.
    demo_forward_test: ClassVar[bool] = False
    # Live execution: after TP1 the stop trails the price by the initial risk instead of waiting
    # for a fixed TP2 only (app.execution.monitor).
    trail_after_tp1: ClassVar[bool] = False
    ttl_bars: ClassVar[int] = 4  # a live signal stays actionable for this many entry bars
    # Live guards (app.signals.engine), checked before a vote counts (and before any AI call):
    # at most this many of the strategy's signals still running, and no new one for this many
    # entry bars after a stop. engine_overrides["max_trades_per_day"] applies live as well.
    max_open_signals: ClassVar[int | None] = None
    loss_cooldown_bars: ClassVar[int] = 0

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        rr1: float = 1.5
        rr2: float = 3.0

    @classmethod
    def profit_lock(cls) -> ProfitLock | None:
        """The strategy's own tested profit lock in R (engine_overrides lock_levels /
        lock_trail): the rule under the settings' "strategy" mode (app.risk.profit_lock)."""
        o = cls.engine_overrides
        levels = o.get("lock_levels")
        return ProfitLock(tuple(levels), "R", bool(o.get("lock_trail"))) if levels else None

    @classmethod
    def signal_risk_reward(cls, vote: Vote, rules: dict[str, Any] | None = None) -> float:
        """The reward/risk the risk check compares with min_risk_reward, under the strategy's
        live `rules` (app.strategies.rules; None = as written in its code).

        A strategy that closes part of the position at TP1 (exit_mode "partial", set in its
        code) earns the weighted average of its two targets, not TP1 alone: half at 1 R + half
        at 2.5 R is 1.75 R. Judging it on TP1 only rejected every small-TP1 scalp. "tp2" earns
        the last target; the others keep TP1."""
        from app.strategies.rules import live_rules

        r = rules or live_rules(cls)
        if r["exit_mode"] == "tp2" and len(vote.take_profits) > 1:
            return abs(vote.take_profits[-1] - vote.entry) / vote.risk
        if r["exit_mode"] != "partial" or cls.engine_overrides.get("exit_mode") != "partial":
            return vote.risk_reward
        if len(vote.take_profits) < 2 or r["trail_after_tp1"]:
            # A trailing rest has no target: TP1 is the only reward known at entry (S4-2).
            return vote.risk_reward
        f = float(r["partial_fraction"])
        r1, r2 = (abs(t - vote.entry) / vote.risk for t in vote.take_profits[:2])
        return f * r1 + (1 - f) * r2

    @classmethod
    def min_risk_reward(cls, configured: float, rules: dict[str, Any] | None = None) -> float:
        """The minimum reward/risk this strategy's signals must show (the risk check).

        The settings' minimum, except for a strategy whose rest trails after TP1: its only known
        target is TP1, so it must be at least TRAIL_MIN_TP1_R (the reviewer's lower bound), and
        its edge is judged by the backtest of those very exits, not by a nominal TP2. Before
        2026-12-16 the reviewer pushed TP2 out until the blend passed, which made the check
        unable to refuse anything (S4-2, docs/plan-ai-scalper-and-coordination.md)."""
        trails = (
            cls.trail_after_tp1
            if rules is None
            else rules["exit_mode"] == "partial" and bool(rules["trail_after_tp1"])
        )
        return TRAIL_MIN_TP1_R if trails else configured

    def __init__(self, params: "Strategy.Params | dict[str, Any] | None" = None) -> None:
        if isinstance(params, BaseModel):
            self.params = params
        else:
            self.params = self.Params(**(params or {}))

    @property
    def required_timeframes(self) -> tuple[Timeframe, ...]:
        return (self.timeframe, *self.higher_timeframes)

    @abstractmethod
    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        """Causal feature frame on the entry timeframe (computed once for the whole history)."""

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        """Bars worth evaluating (a vectorised pre-filter; default: all after warm-up)."""
        mask = np.ones(len(features), dtype=bool)
        mask[: self.warmup] = False
        return mask

    @abstractmethod
    def evaluate(self, ctx: BarContext) -> Vote | None:
        """Decide on the bar at ctx.i, which has just closed."""

    def targets(self, direction: Direction, entry: float, stop: float) -> tuple[float, ...]:
        risk = abs(entry - stop)
        sign = 1 if direction == "BUY" else -1
        p = self.params
        return (entry + sign * p.rr1 * risk, entry + sign * p.rr2 * risk)


REGISTRY: dict[str, type[Strategy]] = {}


def register[S: type[Strategy]](cls: S) -> S:
    REGISTRY[cls.name] = cls
    return cls


def get_strategy(name: str, params: dict[str, Any] | None = None) -> Strategy:
    try:
        return REGISTRY[name](params)
    except KeyError:
        raise KeyError(f"Unknown strategy {name!r}; available: {sorted(REGISTRY)}") from None
