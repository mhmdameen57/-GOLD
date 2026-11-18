"""Pending (LIMIT/STOP) orders, two ways — chosen per order:

  broker    the order rests at the broker (MT5 Buy/Sell Limit/Stop with its SL/TP), so it fills
            even while this machine sleeps. The risk checks run when it is placed; the monitor
            adopts the position when it fills and removes the order at its expiry, on the kill
            switch and on a funded-account breach (whenever the worker is running).
  platform  the signal waits here, `active`, until the quote touches its entry; the monitor then
            executes it at market with every check run again at that moment. Nothing exists at
            the broker: nothing fills while the platform is down, and a gap past the entry is
            refused by the usual price-drift check.

Both are signals with entry_type LIMIT/STOP and a `pending_order` reason naming the trigger.
Their paper outcome is not simulated (outcome "none"): the paper model enters at once.
A broker order is an execution `pending` with details["resting"] until it fills.
"""

from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution import Execution
from app.models.signals import Signal

REASON = "pending_order"
Trigger = Literal["broker", "platform"]


def pending_reason(kind: str, trigger: Trigger) -> dict[str, Any]:
    return {"code": REASON, "params": {"type": kind, "trigger": trigger}}


def trigger_of(signal: Signal) -> Trigger | None:
    """How a LIMIT/STOP signal waits for its entry; None for everything else (executed at
    market, as before)."""
    if signal.entry_type == "MARKET":
        return None
    for reason in (signal.reasons or {}).get("items", []):
        if reason.get("code") == REASON:
            trigger = (reason.get("params") or {}).get("trigger")
            return trigger if trigger in ("broker", "platform") else None
    return None


def is_resting(e: Execution) -> bool:
    """An order placed at the broker that has not filled yet."""
    return e.status == "pending" and bool((e.details or {}).get("resting"))


async def resting_risk(session: AsyncSession) -> Decimal:
    """What the resting orders would risk if they all filled and stopped out."""
    rows = (await session.scalars(select(Execution).where(Execution.status == "pending"))).all()
    return sum((e.risk_amount or Decimal(0) for e in rows if is_resting(e)), Decimal(0))
