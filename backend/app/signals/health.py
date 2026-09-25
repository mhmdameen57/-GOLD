"""Strategy health monitor (P2 report recommendation → P3).

Rolling profit factor of the last `window` resolved signals of a strategy (virtual outcomes, in
R). Below `min_profit_factor` with a full window, automatic execution of that strategy is
switched off and an alert is published. Signals keep flowing; only auto-execution stops.
"""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Health:
    samples: int
    profit_factor: float | None  # None: no losing signal in the window
    healthy: bool


def rolling_health(results_r: Sequence[float], window: int, min_profit_factor: float) -> Health:
    """`results_r` newest last. Unhealthy only when the window is full and PF < minimum."""
    recent = list(results_r)[-window:]
    gains = sum(r for r in recent if r > 0)
    losses = -sum(r for r in recent if r < 0)
    pf = gains / losses if losses > 0 else None
    full = len(recent) >= window
    healthy = not (full and pf is not None and pf < min_profit_factor)
    return Health(len(recent), round(pf, 3) if pf is not None else None, healthy)
