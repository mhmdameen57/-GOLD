"""Profit lock: as a trade's profit reaches each level's trigger, its stop moves to entry + that
level's locked profit (only ever toward profit, at any stage). With `trail`, past the last level
the stop keeps stepping: every further `step` of profit raises it by `step`, keeping the same gap
to the price. The same rule runs in backtests, paper outcomes and live execution.

Example in pips — levels (50 → 0), (100 → 50), trail: at +50 the stop goes to the entry, at +100
to +50, then +150 → +100, +200 → +150… (step = 100 − 50).

Two units:
  R     multiples of the trade's initial risk (a strategy's own tested rule, Strategy.profit_lock)
  pips  fixed price distances from the settings page; XAUUSD: 1 pip = 0.10 of price ($20 = 200 pips)

The settings' `profit_lock_mode` picks the rule: "strategy" (each strategy's own, none when it has
none), "pips" (the same levels for every strategy) or "off".
"""

import math
from dataclasses import dataclass
from typing import Any, Literal

PIP = 0.1  # XAUUSD price units per pip (10 points of 0.01)
EPS = 1e-9  # 5.0 / 0.1 is 49.999…: compare levels with a hair of tolerance
LockUnit = Literal["R", "pips"]
LockMode = Literal["strategy", "pips", "off"]
Level = tuple[float, float]  # (trigger, locked profit), in the lock's unit


def check_levels(levels: list[Level] | tuple[Level, ...]) -> str | None:
    """Why these levels are invalid, or None: each locks less than its trigger, and triggers and
    locked profits both rise from one level to the next."""
    if not levels:
        return "at least one level"
    for i, (trigger, locked) in enumerate(levels):
        if not 0 <= locked < trigger:
            return f"level {i + 1}: the locked profit must be ≥ 0 and below its trigger"
        if i and (trigger <= levels[i - 1][0] or locked < levels[i - 1][1]):
            return f"level {i + 1}: trigger and locked profit must be above level {i}'s"
    return None


@dataclass(frozen=True)
class ProfitLock:
    levels: tuple[Level, ...]
    unit: LockUnit = "R"
    trail: bool = False

    def __post_init__(self) -> None:
        levels = tuple((float(t), float(a)) for t, a in self.levels)
        problem = check_levels(levels)
        if problem:
            raise ValueError(problem)
        object.__setattr__(self, "levels", levels)

    @property
    def step(self) -> float:
        """Spacing of the trailing steps: between the last two triggers (or, with one level,
        its trigger − its locked profit)."""
        (t, a) = self.levels[-1]
        return t - self.levels[-2][0] if len(self.levels) > 1 else t - a

    def locked(self, profit: float) -> float | None:
        """The profit locked once the trade has been `profit` in its favour (same unit), or None
        before the first trigger."""
        best = None
        for trigger, amount in self.levels:
            if profit + EPS >= trigger:
                best = amount
        last_t, last_a = self.levels[-1]
        if self.trail and profit + EPS >= last_t:
            best = last_a + math.floor((profit - last_t) / self.step + EPS) * self.step
        return best

    def to_dict(self) -> dict[str, Any]:
        return {"levels": [list(lv) for lv in self.levels], "unit": self.unit, "trail": self.trail}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "ProfitLock | None":
        if not d:
            return None
        if "trigger" in d:  # one-level format of 2026-10-02
            return cls(((d["trigger"], d.get("amount", 0.0)),), d.get("unit", "R"))
        levels = tuple((float(t), float(a)) for t, a in d["levels"])
        return cls(levels, d.get("unit", "R"), d.get("trail", False))


def resolve(mode: str, levels_pips: list[Level], trail: bool, strategy: Any) -> ProfitLock | None:
    """The rule a trade of `strategy` (a Strategy class, or None) follows under the settings."""
    if mode == "off":
        return None
    if mode == "pips":
        return ProfitLock(tuple(levels_pips), "pips", trail)
    return strategy.profit_lock() if strategy is not None else None


def tightened(
    stop: float, entry: float, buy: bool, lock: ProfitLock, risk: float, best: float
) -> float:
    """The stop after a price of `best` (a bar's most favourable price): entry ± the locked
    profit for that excursion; never looser than `stop`."""
    k = risk if lock.unit == "R" else PIP
    if k <= 0:
        return stop
    amount = lock.locked(((best - entry) if buy else (entry - best)) / k)
    if amount is None:
        return stop
    return max(stop, entry + amount * k) if buy else min(stop, entry - amount * k)
