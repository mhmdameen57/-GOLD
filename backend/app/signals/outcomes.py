"""Virtual outcome of a signal, followed candle by candle (signals-only mode + strategy health).

Same conventions as the backtest engine (app.backtest.engine): the entry fills at the open of the
first candle after the signal bar (buys pay the spread), stop before target within one candle,
half (`partial`) closed at TP1 then stop to break-even, the rest at TP2 (or, with exit_mode
"tp1" / "tp2", the whole trade at that target); an optional profit `lock`
(app.risk.profit_lock) moves the stop toward profit from the next candle. The result is in R,
before commission. Positions still open after `max_hold` close at the
candle close ("timeout").

The strategy's own exit rules are fixed in the state when the trade opens (S0-1 in
docs/plan-ai-scalper-and-coordination.md), so the paper record measures what trades live:
- `time_stop_minutes`: not at TP1 that long after the entry → closed at the close of the candle
  that ends the time ("timeout"), as the backtest's time_stop_bars and the live monitor.
- `trail`: after TP1 there is no TP2; at each candle's close the stop moves to the best price
  since TP1 (bid high / ask low) minus the initial risk, from the next candle, only tightening.
  A trailed exit above break-even is recorded as "tp1" (the target reached), its exit "trail".
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.risk.profit_lock import ProfitLock, tightened

MAX_HOLD = timedelta(days=5)
PARTIAL = 0.5
CANDLE = timedelta(minutes=1)  # the paper record is fed M1 candles (app.signals.tracking)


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
    time_stop_minutes: float | None = None  # fixed at entry: no TP1 that long after it → closed
    trail: bool = False  # fixed at entry: after TP1 the stop trails at the initial risk
    # Fixed at entry (app.strategies.rules): "partial" = `partial` of the trade at TP1, the rest
    # at TP2; "tp1" / "tp2" = the whole trade at that target.
    exit_mode: str = "partial"
    partial: float = PARTIAL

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
    market = c if buy else c + spread  # a close at this candle's close (bid / ask)

    def close(price: float, fraction: float, reason: str) -> None:
        assert state.entry is not None and state.risk  # noqa: S101
        state.realized_r += fraction * sign * (price - state.entry) / state.risk
        state.remaining = round(state.remaining - fraction, 6)
        state.exits.append(
            {"time": state.last_time, "price": round(price, 3), "part": fraction, "reason": reason}
        )

    def done(outcome: str) -> Resolution:
        return Resolution(outcome, round(state.realized_r, 4))

    def trail_from_this_candle() -> None:
        """Known at the candle's close, so the new stop applies from the next one."""
        assert state.risk and state.stop is not None  # noqa: S101
        level = bar_high - state.risk if buy else bar_low + state.risk
        state.stop = max(state.stop, level) if buy else min(state.stop, level)

    if (buy and bar_low <= state.stop) or (not buy and bar_high >= state.stop):
        fill = min(state.stop, bar_open) if buy else max(state.stop, bar_open)
        if state.trail and state.stage == 1 and state.stop != state.entry:
            close(fill, state.remaining, "trail")
            return done("tp1")
        reason = "be" if state.stop != stop_loss else "sl"
        close(fill, state.remaining, reason)
        return done(reason)

    if state.trail and state.stage == 1:  # no TP2: the rest trails
        trail_from_this_candle()
        return _held_too_long(state, candle_time, signal_close, market, close)

    if state.exit_mode in ("tp1", "tp2"):  # one target for the whole trade
        take_profits = [take_profits[-1] if state.exit_mode == "tp2" else take_profits[0]]
    two_targets = len(take_profits) > 1
    target = take_profits[1] if (state.stage == 1 and two_targets) else take_profits[0]
    if (buy and bar_high >= target) or (not buy and bar_low <= target):
        if state.stage == 0 and two_targets:
            close(target, state.partial, "tp1")
            # Break-even from the next candle, unless a profit is already locked above it.
            state.stage = 1
            state.stop = max(state.stop, state.entry) if buy else min(state.stop, state.entry)
            if state.trail:
                trail_from_this_candle()
                return None
            tp2 = take_profits[1]
            if (buy and bar_high >= tp2) or (not buy and bar_low <= tp2):
                close(tp2, state.remaining, "tp2")
                return done("tp2")
            return None
        reason = "tp2" if state.stage == 1 or state.exit_mode == "tp2" else "tp1"
        close(target, state.remaining, reason)
        return done(reason)

    if (
        state.time_stop_minutes is not None
        and state.stage == 0
        and candle_time + CANDLE - signal_close >= timedelta(minutes=state.time_stop_minutes)
    ):
        close(market, state.remaining, "timeout")
        return done("timeout")
    if timed_out := _held_too_long(state, candle_time, signal_close, market, close):
        return timed_out
    if lock is not None:
        best = bar_high if buy else bar_low
        state.stop = tightened(state.stop, state.entry, buy, lock, state.risk, best)
    return None


def _held_too_long(
    state: OutcomeState,
    candle_time: datetime,
    signal_close: datetime,
    market: float,
    close: Callable[[float, float, str], None],
) -> Resolution | None:
    """Still open MAX_HOLD after the signal: closed at this candle's close."""
    if candle_time - signal_close < MAX_HOLD:
        return None
    close(market, state.remaining, "timeout")
    return Resolution("timeout", round(state.realized_r, 4))
