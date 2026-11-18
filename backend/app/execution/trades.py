"""Real trades: the executions on the connected broker account in the trade shape the UI shows
(app.signals.trades.trade_to_dict), so the trades page, the dashboard and the performance page
show the broker's lots, fills and realized P/L instead of the paper model once a broker is
connected. `id` stays the signal id: closing by hand goes through the same endpoint.
"""

from typing import Any

from sqlalchemy import Select, select

from app.data.types import as_utc
from app.execution.service import OPEN_STATUSES
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.sizing import XAUUSD

CONTRACT = float(XAUUSD.contract_size)


def broker_trades_query(account: str, state: str | None = None) -> Select[tuple[Execution, Signal]]:
    """Executions on `account` (login@server) with their signal; failed orders never existed."""
    stmt = (
        select(Execution, Signal)
        .join(Signal, Signal.id == Execution.signal_id)
        .where(Execution.account == account, Execution.status != "failed")
    )
    if state == "open":
        stmt = stmt.where(Execution.status.in_(OPEN_STATUSES))
    elif state == "closed":
        stmt = stmt.where(Execution.status == "closed")
    return stmt


def broker_trade_to_dict(e: Execution, s: Signal) -> dict[str, Any]:
    lots = float(e.lots or 0)
    closed = e.status == "closed"
    entered = e.fill_price is not None and e.status != "pending"
    fill = float(e.fill_price) if e.fill_price is not None else float(e.requested_price or 0)
    risk_per_unit = abs(fill - float(s.stop_loss)) or None
    # The money one R is worth for the whole position, at the actual fill, with the broker's
    # contract and account currency recorded at entry (older rows: 100 oz in USD).
    value = float((e.details or {}).get("value_per_lot") or CONTRACT)
    risk_amount = round(lots * risk_per_unit * value, 2) if risk_per_unit else 0.0
    remaining = 0.0 if closed else (float(e.remaining_lots or 0) / lots if lots else 0.0)
    sign = 1 if e.side == "BUY" else -1
    realized_r = 0.0  # the part closed at TP1 (a partial), at that price
    if e.status == "partial" and e.tp1 is not None and risk_per_unit:
        realized_r = (1 - remaining) * sign * (float(e.tp1) - fill) / risk_per_unit
    pnl = float(e.pnl) if closed and e.pnl is not None else None
    target = e.tp1 if e.stage == 0 and e.tp1 is not None else e.take_profit
    return {
        "id": str(s.id),
        "signal_id": str(s.id),
        "execution_id": str(e.id),
        "source": "broker",
        "ticket": e.ticket,
        "symbol": s.symbol,
        "direction": e.side,
        "timeframe": s.timeframe,
        "strategy": s.strategy,
        "lot": lots,
        "risk_amount": risk_amount,
        "entered": entered,
        "open_price": round(fill, 3),
        "risk_per_unit": risk_per_unit,
        "stop_loss": float(e.stop_loss),
        "initial_stop": float(s.stop_loss),
        "take_profit": float(target) if target is not None else None,
        "take_profits": [float(x) for x in s.take_profits.get("values", [])],
        "remaining": remaining,
        "realized_r": round(realized_r, 4),
        "close_price": None,  # the broker's deal history has it; the P/L is what counts
        "result_r": round(pnl / risk_amount, 4) if pnl is not None and risk_amount else None,
        "pnl": pnl,
        "opened_at": as_utc(e.opened_at or e.created_at).isoformat(),
        "closed_at": as_utc(e.closed_at).isoformat() if closed and e.closed_at else None,
        "close_reason": e.close_reason if closed else None,
        "state": "closed" if closed else "open",
    }
