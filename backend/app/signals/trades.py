"""Paper trades (P4-T16): every approved signal viewed as a position of the paper account.

Until a broker is connected (P5) a "trade" is a signal in PAPER_STATUSES whose virtual outcome is
tracked by app.signals.outcomes. This module gives it the trade shape the UI shows
(frontend/mocks/trades.json), marks open positions to the live quote, and closes one by hand.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import Select, select

from app.data.types import TF_DELTA, as_utc
from app.models.signals import Signal
from app.signals.account import PAPER_STATUSES
from app.signals.outcomes import OutcomeState

QUOTE_KEY = "market:quote:{symbol}"
QUOTE_MAX_AGE = timedelta(seconds=120)
CLOSED = ("sl", "be", "tp1", "tp2", "timeout", "manual")


def trades_query(state: str | None = None) -> Select[tuple[Signal]]:
    """Paper trades: sized, approved signals that were not skipped ('none' = never entered)."""
    stmt = select(Signal).where(
        Signal.status.in_(PAPER_STATUSES), Signal.risk_amount.is_not(None), Signal.outcome != "none"
    )
    if state == "open":
        stmt = stmt.where(Signal.outcome == "pending")
    elif state == "closed":
        stmt = stmt.where(Signal.outcome.in_(CLOSED))
    return stmt


async def latest_quote(redis: Redis, symbol: str, now: datetime) -> dict[str, float] | None:
    """{bid, ask, time} of the live feed, or None when missing or older than QUOTE_MAX_AGE."""
    raw = await redis.get(QUOTE_KEY.format(symbol=symbol))
    if not raw:
        return None
    quote: dict[str, float] = json.loads(raw)
    if now - datetime.fromtimestamp(quote["time"], UTC) > QUOTE_MAX_AGE:
        return None
    return quote


def open_r(state: OutcomeState, direction: str, quote: dict[str, float] | None) -> float | None:
    """R of an open position if closed now (realized part + remaining at bid/ask)."""
    if state.entry is None or not state.risk or quote is None:
        return None
    buy = direction == "BUY"
    exit_price = quote["bid"] if buy else quote["ask"]
    sign = 1 if buy else -1
    return state.realized_r + state.remaining * sign * (exit_price - state.entry) / state.risk


def trade_to_dict(s: Signal, quote: dict[str, float] | None = None) -> dict[str, Any]:
    state = OutcomeState.from_dict(s.outcome_state)
    tps = [float(x) for x in s.take_profits.get("values", [])]
    closed = s.outcome in CLOSED
    risk_amount = float(s.risk_amount) if s.risk_amount is not None else 0.0
    live_r = None if closed else open_r(state, s.direction, quote)
    r = s.result_r if closed else live_r
    next_target = tps[min(state.stage, len(tps) - 1)] if tps else None
    return {
        "id": str(s.id),
        "signal_id": str(s.id),
        "symbol": s.symbol,
        "direction": s.direction,
        "timeframe": s.timeframe,
        "strategy": s.strategy,
        "lot": float(s.lots) if s.lots is not None else None,
        "risk_amount": risk_amount,
        "entered": state.entry is not None,
        "open_price": round(state.entry, 3) if state.entry is not None else float(s.entry),
        "risk_per_unit": state.risk,
        "stop_loss": state.stop if state.stop is not None else float(s.stop_loss),
        "initial_stop": float(s.stop_loss),
        "take_profit": next_target,
        "take_profits": tps,
        "remaining": state.remaining,
        "realized_r": round(state.realized_r, 4),
        "close_price": state.exits[-1]["price"] if closed and state.exits else None,
        "result_r": round(r, 4) if r is not None else None,
        "pnl": round(r * risk_amount, 2) if r is not None else None,
        "opened_at": (
            as_utc(s.candle_time) + TF_DELTA[s.timeframe]  # type: ignore[index]
        ).isoformat(),
        "closed_at": as_utc(s.outcome_at).isoformat() if closed and s.outcome_at else None,
        "close_reason": s.outcome if closed else None,
        "state": "closed" if closed else "open",
    }


def floating_pnl(trades: list[Signal], quote: dict[str, float] | None) -> Decimal:
    total = Decimal(0)
    for s in trades:
        r = open_r(OutcomeState.from_dict(s.outcome_state), s.direction, quote)
        if r is not None and s.risk_amount is not None:
            total += Decimal(str(round(r, 6))) * Decimal(str(s.risk_amount))
    return total


class CloseError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def close_manually(s: Signal, quote: dict[str, float] | None, now: datetime) -> float:
    """Close the remaining position at the live bid/ask. Returns the final R."""
    if s.outcome != "pending":
        raise CloseError("INVALID_STATE", "trade is not open")
    state = OutcomeState.from_dict(s.outcome_state)
    if state.entry is None or not state.risk:
        raise CloseError("NOT_ENTERED", "the entry has not been filled yet")
    if quote is None:
        raise CloseError("NO_PRICE", "no live price to close at")
    r = open_r(state, s.direction, quote)
    assert r is not None  # noqa: S101 — entry, risk and quote are all present
    price = quote["bid"] if s.direction == "BUY" else quote["ask"]
    state.exits.append(
        {
            "time": now.isoformat(),
            "price": round(price, 3),
            "part": state.remaining,
            "reason": "manual",
        }
    )
    state.realized_r, state.remaining = r, 0.0
    s.outcome_state = state.to_dict()
    s.outcome, s.result_r, s.outcome_at = "manual", round(r, 4), now
    return r
