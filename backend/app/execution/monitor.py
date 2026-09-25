"""Open-position management and reconciliation (P5-T05, P5-T06). Runs every few seconds and once
at start-up, so a restart during an open trade loses nothing (NFR-07).

For every execution we manage:
  pending (order result UNKNOWN)  find the position by its reference → adopt it as open; after
                                  UNKNOWN_GRACE with no position → failed (it never existed)
  open, stage 0                   price reached TP1 → close `partial_fraction` of the lots and
                                  move the stop to the fill price (break-even); like the backtest
  partial, trailing strategy      the stop follows the price at the initial risk distance (only
                                  tightening) — the rest runs with no fixed exit
  open/partial, position gone     the broker closed it (SL, TP, stop-out or by hand) → record
                                  the realized P/L from the deal history
Positions carrying our tag that no execution knows about are reported (alert), never touched.
Kill switch with "close positions": every position we manage is closed at market, once.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

import structlog
from sqlalchemy import select

from app.core.audit import audit
from app.core.events import publish
from app.data.types import as_utc
from app.execution.base import BrokerError, BrokerPosition
from app.execution.mt5 import reference_of
from app.execution.service import OPEN_STATUSES, ExecutionService, execution_to_dict
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import get_state
from app.signals.lifecycle import can_transition
from app.signals.serialize import signal_to_dict

log = structlog.get_logger()

UNKNOWN_GRACE = timedelta(minutes=2)
LOT_STEP = Decimal("0.01")
KILL_DONE_KEY = "execution:kill_closed_at"


class Monitor:
    def __init__(
        self, service: ExecutionService, partial_fraction: Decimal = Decimal("0.5")
    ) -> None:
        self.service = service
        self.partial_fraction = partial_fraction

    @property
    def broker(self) -> Any:
        return self.service.broker

    async def run_once(self) -> dict[str, int]:
        svc = self.service
        counts = {"adopted": 0, "partial": 0, "closed": 0, "failed": 0, "orphans": 0, "killed": 0}
        positions = {p.ticket: p for p in await self.broker.positions(svc.config.symbol)}
        by_ref = {p.reference: p for p in positions.values()}
        quote = await self.broker.quote(svc.config.symbol)
        now = datetime.now(UTC)
        async with svc.sessions() as s:
            rows = (
                await s.scalars(select(Execution).where(Execution.status.in_(OPEN_STATUSES)))
            ).all()
            known = {e.ticket for e in rows if e.ticket}
            changed: dict[str, Execution] = {}  # only these are announced
            for e in rows:
                signal = await s.get(Signal, e.signal_id)
                assert signal is not None  # noqa: S101
                if e.status == "pending":
                    found = by_ref.get(reference_of(str(e.signal_id)))
                    if found is not None:
                        self._adopt(e, signal, found, now)
                        known.add(found.ticket)
                        counts["adopted"] += 1
                        changed[str(e.id)] = e
                        await self._log(s, e, "execution.adopted", {"ticket": found.ticket})
                    elif now - as_utc(e.created_at) > UNKNOWN_GRACE:
                        e.status, e.error_code = "failed", e.error_code or "UNKNOWN"
                        if can_transition(signal.status, "failed"):
                            signal.status = "failed"
                        counts["failed"] += 1
                        changed[str(e.id)] = e
                        await self._log(s, e, "execution.failed", {"reason": "no position found"})
                    continue
                pos = positions.get(e.ticket or "")
                if pos is None:
                    await self._closed_by_broker(e, signal, now)
                    counts["closed"] += 1
                    changed[str(e.id)] = e
                    await self._log(s, e, "execution.closed", {"pnl": float(e.pnl or 0)})
                    continue
                if (
                    e.stage == 0
                    and e.tp1 is not None
                    and self._reached_tp1(e, quote.bid, quote.ask)
                ):
                    await self._take_partial(e, signal, pos)
                    counts["partial"] += 1
                    changed[str(e.id)] = e
                    await self._log(
                        s, e, "execution.partial", {"remaining": float(e.remaining_lots or 0)}
                    )
                elif e.stage == 1 and (e.details or {}).get("trail"):
                    moved = await self._trail(e, pos, quote.bid, quote.ask)
                    if moved:
                        changed[str(e.id)] = e
            orphans = [p for t, p in positions.items() if t not in known]
            if orphans:
                counts["orphans"] = len(orphans)
                await publish(
                    svc.redis,
                    "system",
                    "execution.orphan",
                    {"tickets": [p.ticket for p in orphans]},
                )
            counts["killed"] = await self._kill_switch(s, rows, positions)
            await s.commit()
            for e in changed.values():
                signal = await s.get(Signal, e.signal_id)
                data = execution_to_dict(e)
                await publish(svc.redis, "trades", "trade.updated", data)
                if e.status in ("closed", "failed"):
                    await publish(svc.redis, "trades", f"execution.{e.status}", data)
                if signal is not None:
                    await publish(svc.redis, "signals", "signal.updated", signal_to_dict(signal))
        return counts

    # --- steps ------------------------------------------------------------------------------

    def _adopt(self, e: Execution, signal: Signal, pos: BrokerPosition, now: datetime) -> None:
        e.status, e.ticket = "open", pos.ticket
        e.fill_price, e.lots, e.remaining_lots = pos.open_price, pos.lots, pos.lots
        e.opened_at, e.error_code = now, None
        if can_transition(signal.status, "open"):
            signal.status = "open"

    @staticmethod
    def _reached_tp1(e: Execution, bid: float, ask: float) -> bool:
        tp1 = float(e.tp1 or 0)
        return bid >= tp1 if e.side == "BUY" else ask <= tp1

    async def _take_partial(self, e: Execution, signal: Signal, pos: BrokerPosition) -> None:
        lots = pos.lots
        part = (lots * self.partial_fraction / LOT_STEP).to_integral_value(ROUND_DOWN) * LOT_STEP
        if part >= LOT_STEP and lots - part >= LOT_STEP:
            await self.broker.close(pos.ticket, part)
            e.remaining_lots = lots - part
        # Stop to break-even from here on (also when the position was too small to split).
        await self.broker.modify(pos.ticket, e.fill_price or pos.open_price, e.take_profit)
        e.stop_loss = e.fill_price or pos.open_price
        e.stage, e.status = 1, "partial"
        if can_transition(signal.status, "partially_closed"):
            signal.status = "partially_closed"

    async def _trail(self, e: Execution, pos: BrokerPosition, bid: float, ask: float) -> bool:
        """After TP1: the stop follows the price at the initial risk distance, only tightening,
        never below break-even — the rest of the position has no fixed exit."""
        risk = Decimal(str((e.details or {}).get("risk") or 0))
        if risk <= 0:
            return False
        buy = e.side == "BUY"
        price = Decimal(str(bid if buy else ask))
        target = (price - risk if buy else price + risk).quantize(Decimal("0.01"))
        current = e.stop_loss
        better = target > current if buy else target < current
        # Move in steps of at least 10 % of the risk: fewer broker modifications.
        if not better or abs(target - current) < risk * Decimal("0.1"):
            return False
        await self.broker.modify(pos.ticket, target, e.take_profit)
        e.stop_loss = target
        return True

    async def _closed_by_broker(self, e: Execution, signal: Signal, now: datetime) -> None:
        pnl = await self.broker.realized_pnl(e.ticket or "")
        e.status, e.closed_at = "closed", now
        e.pnl = pnl
        e.remaining_lots = Decimal(0)
        if e.close_reason is None:
            e.close_reason = "broker"  # stop, target, stop-out or closed in the terminal
        if can_transition(signal.status, "closed"):
            signal.status = "closed"

    async def _kill_switch(
        self, s: Any, rows: Sequence[Execution], positions: dict[str, BrokerPosition]
    ) -> int:
        svc = self.service
        state = await get_state(svc.redis, s)
        if not (state.active and state.close_positions):
            return 0
        done = await svc.redis.get(KILL_DONE_KEY)
        if done == state.changed_at:
            return 0  # this activation was handled already
        closed = 0
        for e in rows:
            if e.ticket and e.ticket in positions and e.status in ("open", "partial"):
                try:
                    await self.broker.close(e.ticket)
                    e.close_reason = "kill_switch"
                    closed += 1
                except BrokerError as exc:
                    log.error("kill_close_failed", ticket=e.ticket, error=str(exc))
        await svc.redis.set(KILL_DONE_KEY, state.changed_at or "")
        await audit(
            s,
            actor="system:execution",
            action="execution.kill_close",
            entity="system",
            entity_id="kill_switch",
            payload={"closed": closed},
        )
        return closed

    async def _log(self, s: Any, e: Execution, action: str, payload: dict[str, Any]) -> None:
        await audit(
            s,
            actor="system:execution",
            action=action,
            entity="signal",
            entity_id=str(e.signal_id),
            payload=payload,
        )
