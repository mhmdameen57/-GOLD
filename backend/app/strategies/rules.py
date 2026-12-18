"""A strategy's live trading rules: its exits and its daily guards.

Each strategy states the rules it was tested with in code (`engine_overrides`, `trail_after_tp1`).
The settings page may change them per strategy; the change is stored in strategy_configs.rules
(only what differs from the code) and read by everything that trades:

- exit_mode / partial_fraction / trail_after_tp1 / time_stop_bars: fixed when a trade opens,
  live (app.execution.service → monitor) and on paper (app.signals.tracking): a change applies
  to the next trade, never to one already open.
- max_trades_per_day / max_consecutive_losses: checked before each new signal
  (app.signals.engine), so a change applies from the next candle.

"trail" (a trailing stop with no target, tsmom) needs data only that strategy computes: it can
be neither chosen for another strategy nor left by the one that has it.
"""

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from app.strategies.base import Strategy

RULE_KEYS = (
    "exit_mode",
    "partial_fraction",
    "trail_after_tp1",
    "time_stop_bars",
    "max_trades_per_day",
    "max_consecutive_losses",
)


class LiveRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_mode: Literal["partial", "tp1", "tp2", "trail"] = "partial"
    partial_fraction: float = Field(0.5, ge=0.1, le=0.9)
    trail_after_tp1: bool = False
    time_stop_bars: int | None = Field(None, ge=1, le=10_000)
    max_trades_per_day: int | None = Field(None, ge=1, le=100)
    max_consecutive_losses: int | None = Field(None, ge=1, le=100)


def default_rules(cls: "type[Strategy]") -> dict[str, Any]:
    """The rules written in the strategy's code: what it was tested with."""
    o = cls.engine_overrides
    return {
        "exit_mode": o.get("exit_mode", "partial"),
        "partial_fraction": float(o.get("partial_fraction", 0.5)),
        "trail_after_tp1": bool(cls.trail_after_tp1),
        "time_stop_bars": o.get("time_stop_bars"),
        "max_trades_per_day": o.get("max_trades_per_day"),
        "max_consecutive_losses": o.get("max_consecutive_losses"),
    }


def live_rules(cls: "type[Strategy]", stored: dict[str, Any] | None = None) -> dict[str, Any]:
    """The rules the strategy trades with now: the code's, with the settings page's changes.
    A stored value that no longer validates (an old row, a renamed key) is ignored."""
    merged = default_rules(cls)
    for key, value in (stored or {}).items():
        if key in RULE_KEYS:
            try:
                merged[key] = getattr(LiveRules(**{key: value}), key)
            except ValueError:
                continue
    if (merged["exit_mode"] == "trail") != (default_rules(cls)["exit_mode"] == "trail"):
        merged["exit_mode"] = default_rules(cls)["exit_mode"]
    return merged


class RulesError(ValueError):
    pass


def changed_rules(cls: "type[Strategy]", wanted: dict[str, Any]) -> dict[str, Any]:
    """Validate a full or partial set of rules from the settings page; returns what differs from
    the code, the value to store. Raises RulesError (pydantic's errors for bad values)."""
    unknown = set(wanted) - set(RULE_KEYS)
    if unknown:
        raise RulesError(f"unknown rules {sorted(unknown)}")
    defaults = default_rules(cls)
    rules = LiveRules(**{**defaults, **wanted}).model_dump()
    if rules["exit_mode"] == "trail" and defaults["exit_mode"] != "trail":
        raise RulesError(f"{cls.name} has no trailing-stop data (exit_mode trail)")
    if defaults["exit_mode"] == "trail" and rules["exit_mode"] != "trail":
        raise RulesError(f"{cls.name} exits on its own trailing stop only")
    return {k: v for k, v in rules.items() if v != defaults[k]}


def backtest_rules(cls: "type[Strategy]", stored: dict[str, Any] | None = None) -> dict[str, Any]:
    """The live rules as backtest engine settings: the code's own overrides (minus the profit
    lock, which the run sets itself), then every rule the settings page changed."""
    from app.backtest.runner import strategy_rules

    rules = strategy_rules(cls)
    live = live_rules(cls, stored)
    defaults = default_rules(cls)
    rules |= {k: live[k] for k in RULE_KEYS if live[k] != defaults[k]}
    return rules
