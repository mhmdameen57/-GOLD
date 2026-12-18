"""Open-position management and reconciliation (P5-T05, P5-T06). Runs every few seconds and once
at start-up, so a restart during an open trade loses nothing (NFR-07).

For every execution we manage:
  pending (order result UNKNOWN)  find the position by its reference → adopt it as open; after
                                  UNKNOWN_GRACE with no position → failed (it never existed)
  pending, resting LIMIT/STOP     filled → adopted as open; still resting at its expiry or with
                                  the kill switch on → removed; gone without a position → it
                                  filled and closed already, or was removed at the broker
  waiting signal (platform)       the quote touched its entry → executed at market with every
                                  check run again; refused → the signal is cancelled
                                  (app.execution.pending)
  open, stage 0, too old          the strategy's `time_stop_bars` passed without TP1 → closed at
                                  market ("timeout"), as in the backtest
  open, stage 0                   price reached TP1 → close `partial_fraction` of the lots and
                                  move the stop to the fill price (break-even); like the backtest.
                                  The time stop and the part are fixed at entry from the strategy's
                                  live rules (app.strategies.rules); tp1/tp2 exits skip this step
  partial, trailing strategy      the stop follows the price at the initial risk distance (only
                                  tightening) — the rest runs with no fixed exit
  otherwise, with a profit lock   price `trigger` in profit → stop to entry + `amount` (the
                                  settings' rule, fixed at entry: app.risk.profit_lock)
  open/partial, position gone     the broker closed it (SL, TP, stop-out or by hand) → record
                                  the realized P/L from the deal history
  closed, P/L missing             the history lagged the close: asked again every PNL_RETRY
Positions carrying our tag that no execution knows about are reported (alert), never touched.
Kill switch with "close positions": every position we manage is closed at market, once.
Funded-account cap or profit target reached by the equity (app.risk.prop): every position on the
account is closed, manual ones too; the total cap also turns the kill switch on.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

import structlog
from sqlalchemy import or_, select

from app.core.audit import audit
from app.core.events import publish
from app.data.types import TF_DELTA, as_utc
from app.execution.base import BrokerError, BrokerOrder, BrokerPosition, Quote, touched
from app.execution.mt5 import reference_of
from app.execution.pending import is_resting, trigger_of
from app.execution.service import (
    OPEN_STATUSES,
    ExecutionRefusedError,
    ExecutionService,
    execution_to_dict,
    prop_state,
)
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import get_state, set_state
from app.risk.profit_lock import ProfitLock, tightened
from app.risk.prop import (
    PROP_TARGET_REACHED,
    PROP_TOTAL_LIMIT,
    breach,
    losses,
    report,
    target_reached,
)
from app.signals.lifecycle import can_transition
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY

log = structlog.get_logger()

UNKNOWN_GRACE = timedelta(minutes=2)
# The broker's deal history can lag the close: a P/L missing then is asked for again.
PNL_RETRY = timedelta(minutes=1)
PNL_LOOKBACK = timedelta(days=30)
LOT_STEP = Decimal("0.01")
KILL_DONE_KEY = "execution:kill_closed_at"
BE_PENDING = "break_even_pending"  # details flag: TP1 taken, break-even stop not yet accepted
REFUSAL_KEY = "execution:refused:{execution}:{code}"
REFUSAL_ALERT_EVERY = timedelta(minutes=10)
TRIGGER_ACTOR = "system:trigger"  # executes a platform-side LIMIT/STOP when its entry is touched


def _level(value: Decimal | None) -> str:
    return "none" if value is None else format(Decimal(value).normalize(), "f")


class Monitor:
    def __init__(
        self, service: ExecutionService, partial_fraction: Decimal = Decimal("0.5")
    ) -> None:
        self.service = service
        self.partial_fraction = partial_fraction
        self.prop_report: dict[str, Any] | None = None  # last funded-account numbers (status)
        self._pnl_asked_at: datetime | None = None
        # The broker account connected now (BrokerAccount.label), set by the worker on connect.
        # E7: executions of another account are left alone. Their positions are not on this one,
        # so they used to be marked closed (and their P/L lost) when the owner switched accounts.
        self.account: str | None = None

    @property
    def broker(self) -> Any:
        return self.service.broker

    def _this_account(self) -> list[Any]:
        """Conditions limiting executions to the connected account (E7); none before connect."""
        if not self.account:
            return []
        return [or_(Execution.account == self.account, Execution.account.is_(None))]

    async def run_once(self) -> dict[str, int]:
        svc = self.service
        counts = dict.fromkeys(
            (
                "adopted",
                "partial",
                "closed",
                "failed",
                "orphans",
                "killed",
                "prop",
                "timeout",
                "triggered",
                "cancelled",
                "settled",
            ),
            0,
        )
        quote = await self.broker.quote(svc.config.symbol)
        now = datetime.now(UTC)
        # First, so the positions they open are in the snapshot below.
        counts["triggered"] = await self._trigger_waiting(quote, now)
        # Orders before positions: an order that fills in between is then seen as a position.
        orders = {o.ticket: o for o in await self.broker.pending_orders(svc.config.symbol)}
        orders_by_ref = {o.reference: o for o in orders.values()}
        positions = {p.ticket: p for p in await self.broker.positions(svc.config.symbol)}
        by_ref = {p.reference: p for p in positions.values()}
        async with svc.sessions() as s:
            rows = (
                await s.scalars(
                    select(Execution).where(
                        Execution.status.in_(OPEN_STATUSES), *self._this_account()
                    )
                )
            ).all()
            known = {e.ticket for e in rows if e.ticket}
            changed: dict[str, Execution] = {}  # only these are announced
            kill = (await get_state(svc.redis, s)).active
            for e in rows:
                signal = await s.get(Signal, e.signal_id)
                assert signal is not None  # noqa: S101
                # One position's refusal (requote, invalid stops, market closed) must not stop
                # the others, the kill switch or the funded-account guard: it used to abort the
                # pass and roll back what the broker had already done (a TP1 half closed again
                # on every pass). A lost connection still ends the pass, keeping what was done.
                try:
                    await self._manage(
                        s, e, signal, quote, now, kill, positions, by_ref, orders,
                        orders_by_ref, known, counts, changed,
                    )  # fmt: skip
                except BrokerError as exc:
                    if exc.code == "BROKER_DISCONNECTED":
                        await s.commit()
                        raise
                    await self._refused(s, e, exc)
            # Saved before the account-wide steps: a failure there keeps the row changes.
            await s.commit()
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
            counts["prop"] = await self._prop_guard(s, rows, now)
            counts["settled"] = await self._settle_pnl(s, now)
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

    async def _manage(
        self,
        s: Any,
        e: Execution,
        signal: Signal,
        quote: Quote,
        now: datetime,
        kill: bool,
        positions: dict[str, BrokerPosition],
        by_ref: dict[str, BrokerPosition],
        orders: dict[str, BrokerOrder],
        orders_by_ref: dict[str, BrokerOrder],
        known: set[str],
        counts: dict[str, int],
        changed: dict[str, Execution],
    ) -> None:
        """One execution's step of the pass. A BrokerError leaves the row as the broker last
        confirmed it: every field is set right after the broker call it depends on."""
        if e.status == "pending":
            ref = reference_of(str(e.signal_id))
            found = by_ref.get(ref)
            if found is not None:
                action = "execution.filled" if is_resting(e) else "execution.adopted"
                self._adopt(e, signal, found, now)
                known.add(found.ticket)
                counts["adopted"] += 1
                changed[str(e.id)] = e
                await self._log(s, e, action, {"ticket": found.ticket})
            elif is_resting(e):
                if await self._resting(s, e, signal, orders, now, kill):
                    counts["closed" if e.status == "closed" else "cancelled"] += 1
                    changed[str(e.id)] = e
            elif (order := orders_by_ref.get(ref)) is not None:
                # The answer was lost but the LIMIT/STOP order rests at the broker.
                self._adopt_order(e, signal, order)
                changed[str(e.id)] = e
                await self._log(s, e, "execution.adopted", {"order": order.ticket})
            elif now - as_utc(e.created_at) > UNKNOWN_GRACE:
                e.status, e.error_code = "failed", e.error_code or "UNKNOWN"
                if can_transition(signal.status, "failed"):
                    signal.status = "failed"
                counts["failed"] += 1
                changed[str(e.id)] = e
                await self._log(s, e, "execution.failed", {"reason": "no position found"})
            return
        pos = positions.get(e.ticket or "")
        if pos is None:
            await self._closed_by_broker(e, signal, now)
            counts["closed"] += 1
            changed[str(e.id)] = e
            await self._log(s, e, "execution.closed", {"pnl": float(e.pnl or 0)})
            return
        if e.stage == 0 and e.close_reason is None and self._time_stop_due(e, signal, now):
            # Recorded as closed on the next pass, when the position is gone.
            await self.broker.close(pos.ticket)
            e.close_reason = "timeout"
            counts["timeout"] += 1
            changed[str(e.id)] = e
            await self._log(s, e, "execution.time_stop", {"ticket": pos.ticket})
            return
        if e.stage == 0 and e.tp1 is not None and self._reached_tp1(e, quote.bid, quote.ask):
            changed[str(e.id)] = e  # before the broker calls: the half may close, then a refusal
            try:
                await self._take_partial(e, signal, pos)
            finally:  # TP1 taken, even if the break-even stop that follows was refused
                if e.stage == 1:
                    counts["partial"] += 1
                    remaining = float(e.remaining_lots or 0)
                    await self._log(s, e, "execution.partial", {"remaining": remaining})
        elif e.stage == 1 and (e.details or {}).get(BE_PENDING):
            # TP1 was taken but the broker refused the break-even stop then: ask again.
            await self._break_even(e, pos)
            changed[str(e.id)] = e
            await self._log(s, e, "execution.break_even", {"stop_loss": float(e.stop_loss)})
        elif e.stage == 1 and (e.details or {}).get("trail"):
            moved = await self._trail(e, pos, quote.bid, quote.ask)
            if moved:
                changed[str(e.id)] = e
        elif await self._lock_profit(e, signal, pos, quote.bid, quote.ask):
            changed[str(e.id)] = e
            await self._log(s, e, "execution.profit_locked", {"stop_loss": float(e.stop_loss)})

    async def _refused(self, s: Any, e: Execution, exc: BrokerError) -> None:
        """A broker refusal for one position: logged every time, alerted and audited once per
        position and code every REFUSAL_ALERT_EVERY (the monitor retries every few seconds)."""
        log.error("monitor_broker_refused", execution=str(e.id), code=exc.code, error=exc.message)
        key = REFUSAL_KEY.format(execution=e.id, code=exc.code)
        try:
            first = await self.service.redis.set(
                key, "1", nx=True, ex=int(REFUSAL_ALERT_EVERY.total_seconds())
            )
        except Exception:  # the alert is best effort, the retry is not
            first = False
        if not first:
            return
        payload = {"ticket": e.ticket, "code": exc.code, "message": exc.message}
        await self._log(s, e, "execution.broker_refused", payload)
        await publish(
            self.service.redis, "system", "execution.failed", {"execution_id": str(e.id), **payload}
        )

    def _adopt(self, e: Execution, signal: Signal, pos: BrokerPosition, now: datetime) -> None:
        e.status, e.ticket = "open", pos.ticket
        e.fill_price, e.lots, e.remaining_lots = pos.open_price, pos.lots, pos.lots
        e.opened_at, e.error_code = now, None
        if can_transition(signal.status, "open"):
            signal.status = "open"

    @staticmethod
    def _adopt_order(e: Execution, signal: Signal, order: BrokerOrder) -> None:
        e.ticket, e.error_code = order.ticket, None
        e.details = {
            **(e.details or {}),
            "resting": True,
            "kind": order.kind,
            "expires_at": as_utc(signal.valid_until).isoformat(),
        }

    async def _resting(
        self,
        s: Any,
        e: Execution,
        signal: Signal,
        orders: dict[str, BrokerOrder],
        now: datetime,
        kill: bool,
    ) -> bool:
        """A resting order that has not shown up as a position. True when its row changed."""
        expired = now >= as_utc(signal.valid_until)
        if e.ticket in orders:
            reason = "expired" if expired else "kill_switch" if kill else None
            return reason is not None and await self._cancel(s, e, signal, now, reason)
        if await self.broker.position_traded(e.ticket or ""):
            # Filled and closed between two passes (or while we were away). The P/L may still
            # be missing while the closing deal lags: _settle_pnl asks again.
            pnl = await self.broker.realized_pnl(e.ticket or "")
            e.status, e.closed_at, e.pnl = "closed", now, pnl
            e.fill_price, e.remaining_lots, e.close_reason = e.requested_price, Decimal(0), "broker"
            for step in ("open", "closed"):
                if can_transition(signal.status, step):
                    signal.status = step
            await self._log(
                s, e, "execution.closed", {"pnl": float(pnl) if pnl is not None else None}
            )
            return True
        # Removed at the broker: its own expiry, or deleted by hand in the terminal.
        self._order_gone(e, signal, now, "expired" if expired else "cancelled")
        await self._log(s, e, "execution.order_removed", {"reason": e.error_code})
        return True

    async def _cancel(
        self, s: Any, e: Execution, signal: Signal, now: datetime, reason: str
    ) -> bool:
        """Remove a resting order at the broker. False when it is no longer there (it has just
        filled): the next pass adopts the position."""
        try:
            await self.broker.cancel_order(e.ticket or "")
        except BrokerError as exc:
            if exc.code == "BROKER_DISCONNECTED":
                raise
            log.warning("cancel_order_failed", ticket=e.ticket, error=str(exc))
            return False
        self._order_gone(e, signal, now, reason)
        await self._log(s, e, "execution.order_removed", {"reason": e.error_code})
        return True

    @staticmethod
    def _order_gone(e: Execution, signal: Signal, now: datetime, reason: str) -> None:
        e.status, e.closed_at, e.remaining_lots = "failed", now, Decimal(0)
        e.error_code = f"ORDER_{reason.upper()}"  # ORDER_EXPIRED, ORDER_CANCELLED, ...
        if can_transition(signal.status, "cancelled"):
            signal.status, signal.reject_reason = "cancelled", e.error_code

    async def cancel(self, execution_id: str, actor: str) -> bool:
        """Remove a resting order on request (worker command). False when it is not resting
        any more (filled, expired or already removed)."""
        svc = self.service
        async with svc.sessions() as s:
            e = await s.get(Execution, uuid.UUID(execution_id))
            if e is None or not is_resting(e):
                return False
            signal = await s.get(Signal, e.signal_id)
            assert signal is not None  # noqa: S101
            done = await self._cancel(s, e, signal, datetime.now(UTC), "cancelled")
            if done:
                await audit(
                    s,
                    actor=actor,
                    action="execution.cancel_requested",
                    entity="signal",
                    entity_id=str(e.signal_id),
                    payload={"order": e.ticket},
                )
            await s.commit()
            if done:
                await publish(svc.redis, "trades", "trade.updated", execution_to_dict(e))
                await publish(svc.redis, "signals", "signal.updated", signal_to_dict(signal))
        return done

    async def modify(
        self,
        execution_id: str,
        actor: str,
        *,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        tp1: Decimal | None = None,
    ) -> tuple[str | None, str]:
        """Move an open position's stop and/or targets on request (worker command), audited
        either way: (None, what changed) or (refusal code, why).

        The stop must stay on the losing side of the price and may not go beyond the original
        stop (the lot was sized on it); targets stay on the winning side, TP1 before the final
        one. The stop and final target are changed at the broker, TP1 is the platform's."""
        svc = self.service
        async with svc.sessions() as s:
            e = await s.get(Execution, uuid.UUID(execution_id))
            signal = await s.get(Signal, e.signal_id) if e is not None else None
            if e is None or signal is None:
                return "NOT_OPEN", "unknown trade"
            code: str | None
            if e.status not in ("open", "partial") or not e.ticket:
                code, why = "NOT_OPEN", f"the trade is {e.status}"  # closed meanwhile
            else:
                quote = await self.broker.quote(svc.config.symbol)
                code, why = self._check_levels(e, signal, quote, stop_loss, take_profit, tp1)
            if code is None:
                stop = stop_loss if stop_loss is not None else e.stop_loss
                target = take_profit if take_profit is not None else e.take_profit
                try:
                    if stop != e.stop_loss or target != e.take_profit:
                        await self.broker.modify(e.ticket, stop, target)
                except BrokerError as exc:
                    if exc.code == "BROKER_DISCONNECTED":
                        raise
                    code, why = exc.code, exc.message
                else:
                    before = {"stop_loss": e.stop_loss, "take_profit": e.take_profit, "tp1": e.tp1}
                    e.stop_loss, e.take_profit = stop, target
                    if stop_loss is not None and (e.details or {}).get(BE_PENDING):
                        # The person chose the stop: no break-even retry overwrites it.
                        e.details = {k: v for k, v in (e.details or {}).items() if k != BE_PENDING}
                    if tp1 is not None:
                        e.tp1 = tp1
                    after = {"stop_loss": e.stop_loss, "take_profit": e.take_profit, "tp1": e.tp1}
                    why = ", ".join(
                        f"{k} {_level(before[k])} → {_level(after[k])}"
                        for k in before
                        if before[k] != after[k]
                    )
            await audit(
                s,
                actor=actor,
                action="execution.modified" if code is None else "execution.modify_refused",
                entity="signal",
                entity_id=str(e.signal_id),
                reason=code,
                payload={"message": why},
            )
            await s.commit()
            if code is None:
                await publish(svc.redis, "trades", "trade.updated", execution_to_dict(e))
        return code, why

    @staticmethod
    def _check_levels(
        e: Execution,
        signal: Signal,
        quote: Quote,
        stop_loss: Decimal | None,
        take_profit: Decimal | None,
        tp1: Decimal | None,
    ) -> tuple[str | None, str]:
        buy = e.side == "BUY"
        sign = 1 if buy else -1
        exit_price = Decimal(str(quote.bid if buy else quote.ask))  # where it would close now
        losing, winning = ("below", "above") if buy else ("above", "below")
        if stop_loss is None and take_profit is None and tp1 is None:
            return "NOTHING_TO_CHANGE", "give a stop_loss, take_profit or tp1"
        if stop_loss is not None:
            original = Decimal(str(signal.stop_loss))
            if sign * (exit_price - stop_loss) <= 0:
                return "INVALID_STOPS", f"the stop must be {losing} the price {exit_price}"
            if sign * (stop_loss - original) < 0:
                return (
                    "STOP_WIDENED",
                    f"the stop may not go {losing} the original {original}: the lot "
                    f"({e.lots}) was sized on it",
                )
        for name, level in (("take_profit", take_profit), ("tp1", tp1)):
            if level is not None and sign * (level - exit_price) <= 0:
                return "INVALID_STOPS", f"{name} must be {winning} the price {exit_price}"
        if tp1 is not None and (e.stage != 0 or e.tp1 is None):
            return "NO_TP1", "TP1 was taken already, or this trade has none"
        first = tp1 if tp1 is not None else e.tp1
        final = take_profit if take_profit is not None else e.take_profit
        if e.stage == 0 and first is not None and final is not None and sign * (final - first) < 0:
            return "BAD_TARGETS", f"TP1 {first} must come before the final target {final}"
        return None, ""

    async def _trigger_waiting(self, quote: Quote, now: datetime) -> int:
        """Execute the platform-side LIMIT/STOP signals whose entry the quote has touched."""
        svc = self.service
        async with svc.sessions() as s:
            waiting = (
                await s.scalars(
                    select(Signal).where(
                        Signal.status == "active", Signal.entry_type.in_(("LIMIT", "STOP"))
                    )
                )
            ).all()
            due = [
                str(x.id)
                for x in waiting
                if trigger_of(x) == "platform"
                and as_utc(x.valid_until) > now
                and touched(x.direction, x.entry_type, quote.bid, quote.ask, float(x.entry))
            ]
        for signal_id in due:
            try:
                await svc.execute(signal_id, TRIGGER_ACTOR)
            except ExecutionRefusedError as exc:  # never retried: the signal is over
                async with svc.sessions() as s:
                    signal = await s.get(Signal, uuid.UUID(signal_id))
                    if signal is not None and signal.status == "active":
                        signal.status, signal.reject_reason = "cancelled", exc.code
                        await s.commit()
                        await s.refresh(signal)
                        await publish(
                            svc.redis, "signals", "signal.updated", signal_to_dict(signal)
                        )
        return len(due)

    @staticmethod
    def _time_stop_due(e: Execution, signal: Signal, now: datetime) -> bool:
        """The strategy's time stop in entry-timeframe bars, as fixed at entry (its live rules,
        app.strategies.rules); a trade opened before that was recorded uses the code's."""
        cls = REGISTRY.get(signal.strategy)
        if cls is None or e.opened_at is None:
            return False
        details = e.details or {}
        bars = (
            details["time_stop_bars"]
            if "time_stop_bars" in details
            else cls.engine_overrides.get("time_stop_bars")
        )
        if not bars:
            return False
        return now - as_utc(e.opened_at) >= TF_DELTA[cls.timeframe] * int(bars)

    @staticmethod
    def _reached_tp1(e: Execution, bid: float, ask: float) -> bool:
        tp1 = float(e.tp1 or 0)
        return bid >= tp1 if e.side == "BUY" else ask <= tp1

    async def _take_partial(self, e: Execution, signal: Signal, pos: BrokerPosition) -> None:
        details = e.details or {}
        step = Decimal(str(details.get("lot_step") or LOT_STEP))
        min_lot = Decimal(str(details.get("min_lot") or LOT_STEP))
        lots = pos.lots
        # The part fixed at entry (the strategy's live rules); older trades: the default.
        fraction = Decimal(str(details.get("partial_fraction") or self.partial_fraction))
        part = (lots * fraction / step).to_integral_value(ROUND_DOWN) * step
        if part >= min_lot and lots - part >= min_lot:
            await self.broker.close(pos.ticket, part)
            e.remaining_lots = lots - part
        # TP1 is done from here on, whatever happens to the stop below: if the break-even
        # modification is refused, the next pass must retry it, not close half again.
        e.stage, e.status = 1, "partial"
        if can_transition(signal.status, "partially_closed"):
            signal.status = "partially_closed"
        # Stop to break-even from here on (also when the position was too small to split),
        # unless a profit is already locked above it (_lock_profit).
        entry = e.fill_price or pos.open_price
        if entry > e.stop_loss if e.side == "BUY" else entry < e.stop_loss:
            e.details = {**details, BE_PENDING: True}
            await self._break_even(e, pos)

    async def _break_even(self, e: Execution, pos: BrokerPosition) -> None:
        """Move the stop to the fill price; the pending flag is cleared only once accepted."""
        entry = e.fill_price or pos.open_price
        await self.broker.modify(pos.ticket, entry, e.take_profit)
        e.stop_loss = entry
        e.details = {k: v for k, v in (e.details or {}).items() if k != BE_PENDING}

    async def _lock_profit(
        self, e: Execution, signal: Signal, pos: BrokerPosition, bid: float, ask: float
    ) -> bool:
        """The profit lock fixed at entry (app.risk.profit_lock): once the price is `trigger` in
        profit, the stop moves to entry + `amount` — only tightening. R is measured from the
        fill to the signal's stop."""
        lock = ProfitLock.from_dict((e.details or {}).get("profit_lock"))
        if lock is None:
            return False
        buy = e.side == "BUY"
        entry = float(e.fill_price or pos.open_price)
        risk = abs(entry - float(signal.stop_loss))
        if risk <= 0:
            return False
        moved = tightened(float(e.stop_loss), entry, buy, lock, risk, bid if buy else ask)
        target = Decimal(str(moved)).quantize(Decimal("0.01"))
        # Compared at the broker's precision: a stop stored as 4119.378 sits at 4119.38 there,
        # and "moving" it to 4119.38 is a no-op the broker refuses (retcode 10025).
        current = Decimal(str(e.stop_loss)).quantize(Decimal("0.01"))
        if not (target > current if buy else target < current):
            return False  # not reached, or already there (or better)
        await self.broker.modify(pos.ticket, target, e.take_profit)
        e.stop_loss = target
        return True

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

    async def _settle_pnl(self, s: Any, now: datetime) -> int:
        """Closed trades recorded without a P/L (the deal history lagged the close): ask the
        broker again, at most every PNL_RETRY."""
        if self._pnl_asked_at is not None and now - self._pnl_asked_at < PNL_RETRY:
            return 0
        self._pnl_asked_at = now
        rows = (
            await s.scalars(
                select(Execution).where(
                    Execution.status == "closed",
                    Execution.pnl.is_(None),
                    Execution.ticket.is_not(None),
                    Execution.closed_at >= now - PNL_LOOKBACK,
                    *self._this_account(),  # another account's deals are not in this history
                )
            )
        ).all()
        settled = 0
        for e in rows:
            pnl = await self.broker.realized_pnl(e.ticket)
            if pnl is None:
                continue
            e.pnl = pnl
            settled += 1  # not re-announced: the close was
            await self._log(s, e, "execution.pnl_settled", {"pnl": float(pnl)})
        return settled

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
        failed: list[str] = []
        for e in rows:
            if e.ticket and e.ticket in positions and e.status in ("open", "partial"):
                try:
                    await self.broker.close(e.ticket)
                    e.close_reason = "kill_switch"
                    closed += 1
                except BrokerError as exc:
                    log.error("kill_close_failed", ticket=e.ticket, error=str(exc))
                    failed.append(e.ticket)
        if failed:
            # Not done: the positions still open are closed on the next pass (requote, market
            # closed, connection lost). Marking it done left them open for good.
            if closed:
                await self._kill_audit(s, closed, failed)
            await self._alert_kill_failed(failed)
            return closed
        await svc.redis.set(KILL_DONE_KEY, state.changed_at or "")
        await self._kill_audit(s, closed, failed)
        return closed

    async def _kill_audit(self, s: Any, closed: int, failed: list[str]) -> None:
        await audit(
            s,
            actor="system:execution",
            action="execution.kill_close",
            entity="system",
            entity_id="kill_switch",
            payload={"closed": closed, "failed": failed},
        )

    async def _alert_kill_failed(self, tickets: list[str]) -> None:
        """Once per REFUSAL_ALERT_EVERY while some positions resist the kill switch."""
        redis = self.service.redis
        try:
            first = await redis.set(
                "execution:kill_close_failed", "1", nx=True,
                ex=int(REFUSAL_ALERT_EVERY.total_seconds()),
            )  # fmt: skip
        except Exception:  # the alert is best effort, the retry is not
            return
        if first:
            await publish(redis, "system", "execution.kill_close_failed", {"tickets": tickets})

    async def _prop_guard(self, s: Any, rows: Sequence[Execution], now: datetime) -> int:
        """A funded-account cap reached by the equity: close every position on the account (the
        firm counts manual ones too); the total cap also turns the kill switch on. The profit
        target reached: the same, to lock the phase in."""
        svc = self.service
        rules = svc.config.prop
        if rules is None or not rules.enabled:
            return 0
        state = await prop_state(self.broker, now)
        self.prop_report = report(rules, state)
        code = breach(rules, state) or (
            PROP_TARGET_REACHED if target_reached(rules, state) else None
        )
        if code is None:
            return 0
        _, tickets = await self.broker.exposure()
        closed = 0
        for ticket in tickets:
            try:
                await self.broker.close(ticket)
                closed += 1
            except BrokerError as exc:
                log.error("prop_close_failed", ticket=ticket, error=str(exc))
        reason = "prop_target" if code == PROP_TARGET_REACHED else "prop_limit"
        for e in rows:
            if e.ticket in tickets and e.status in ("open", "partial"):
                e.close_reason = reason
            elif is_resting(e):  # nothing new may open either
                signal = await s.get(Signal, e.signal_id)
                if signal is not None and await self._cancel(s, e, signal, now, reason):
                    closed += 1
        kill = code == PROP_TOTAL_LIMIT and not (await get_state(svc.redis, s)).active
        if closed or kill:
            loss = losses(rules, state)
            log.warning(
                "prop_limit_reached",
                code=code,
                closed=closed,
                **{k: float(v) for k, v in loss.items()},
            )
            await audit(
                s,
                actor="system:execution",
                action="execution.prop_limit",
                entity="system",
                entity_id="prop",
                reason=code,
                payload={
                    "closed": closed,
                    "equity": float(state.equity),
                    "daily_loss": float(loss["daily"]),
                    "total_loss": float(loss["total"]),
                },
            )
            await publish(svc.redis, "system", "risk.limit_reached", {"reason": code})
        if kill:
            await set_state(svc.redis, s, active=True, actor="system:prop", close_positions=True)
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
