"""Virtual outcome of a signal, followed candle by candle (signals-only mode + strategy health).

Same conventions as the backtest engine (app.backtest.engine): the entry fills at the open of the
first candle after the signal bar (buys pay the spread), stop before target within one candle,
half closed at TP1 then stop to break-even, the rest at TP2; an optional profit `lock`
(app.risk.profit_lock) moves the stop toward profit from the next candle. The result is in R,
before commission. Positions still open after `max_hold` close at the
candle close ("timeout").
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.risk.profit_lock import ProfitLock, tightened

MAX_HOLD = timedelta(days=5)
PARTIAL = 0.5


@dataclass
class OutcomeState:
    entry: float | None = None
    risk: float | None = None
    stop: float | None = None
    stage: int = 0  # 0 = before TP1, 1 = after the partial at TP1
    remaining: float = 1.0
    realized_r: float = 0.0
    last_time: str | None = None  # last candle processed (ISO)
    exits: list[dict[str, Any]] = field(default_factory=list)
    lock: dict[str, Any] | None = None  # the profit lock fixed at entry (ProfitLock.to_dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "OutcomeState":
        return cls(**d) if d else cls()


@dataclass(frozen=True)
class Resolution:
    outcome: str  # sl | be | tp1 | tp2 | timeout | none
    result_r: float


def step(
    state: OutcomeState,
    *,
    direction: str,
    stop_loss: float,
    take_profits: list[float],
    signal_close: datetime,
    candle_time: datetime,
    o: float,
    h: float,
    lo: float,
    c: float,
    spread: float,
    lock: ProfitLock | None = None,
) -> Resolution | None:
    """Advance with one closed candle (BID prices). Returns a Resolution once finished."""
    buy = direction == "BUY"
    state.last_time = candle_time.isoformat()

    if state.entry is None:
        entry = o + spread if buy else o
        if (buy and entry <= stop_loss) or (not buy and entry >= stop_loss):
            return Resolution("none", 0.0)  # gapped through the stop before entry
        state.entry, state.risk, state.stop = entry, abs(entry - stop_loss), stop_loss

    assert state.entry is not None and state.risk and state.stop is not None  # noqa: S101
    sign = 1 if buy else -1
    bar_open, bar_high, bar_low = (o, h, lo) if buy else (o + spread, h + spread, lo + spread)

    def close(price: float, fraction: float, reason: str) -> None:
        assert state.entry is not None and state.risk  # noqa: S101
        state.realized_r += fraction * sign * (price - state.entry) / state.risk
        state.remaining = round(state.remaining - fraction, 6)
        state.exits.append(
            {"time": state.last_time, "price": round(price, 3), "part": fraction, "reason": reason}
        )

    if (buy and bar_low <= state.stop) or (not buy and bar_high >= state.stop):
        fill = min(state.stop, bar_open) if buy else max(state.stop, bar_open)
        reason = "be" if state.stop != stop_loss else "sl"
        close(fill, state.remaining, reason)
        return Resolution(reason, round(state.realized_r, 4))

    two_targets = len(take_profits) > 1
    target = take_profits[1] if (state.stage == 1 and two_targets) else take_profits[0]
    if (buy and bar_high >= target) or (not buy and bar_low <= target):
        if state.stage == 0 and two_targets:
            close(target, PARTIAL, "tp1")
            # Break-even from the next candle, unless a profit is already locked above it.
            state.stage = 1
            state.stop = max(state.stop, state.entry) if buy else min(state.stop, state.entry)
            tp2 = take_profits[1]
            if (buy and bar_high >= tp2) or (not buy and bar_low <= tp2):
                close(tp2, state.remaining, "tp2")
                return Resolution("tp2", round(state.realized_r, 4))
            return None
        reason = "tp2" if state.stage == 1 else "tp1"
        close(target, state.remaining, reason)
        return Resolution(reason, round(state.realized_r, 4))

    if candle_time - signal_close >= MAX_HOLD:
        close(c if buy else c + spread, state.remaining, "timeout")
        return Resolution("timeout", round(state.realized_r, 4))
    if lock is not None:
        best = bar_high if buy else bar_low
        state.stop = tightened(state.stop, state.entry, buy, lock, state.risk, best)
    return None
