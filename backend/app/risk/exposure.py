"""Coordination between strategies (C2-C5, docs/plan-ai-scalper-and-coordination.md part A).

Strategies run on different timeframes and used to trade independently: an M5 SELL and an M15
BUY from the same quarter-hour close both reached a hedging account, paying two spreads for a
net exposure near zero. One book holds everything open or about to open on the symbol, and one
check decides:

  CONFLICT_OPPOSITE       a trade never opens against a position, a resting order or a live
                          signal on the other side, ours or opened by hand. Nothing already
                          open is closed for it: the first idea keeps the market.
  CONFLICT_SIMULTANEOUS   (signal engine) every opposite item is a signal from a bar that closed
                          at the same instant and no order was sent for it yet: the two disagree,
                          so neither trades (the engine cancels the other one).
  EXPOSURE_DIRECTION_CAP  the money at risk on one side, this trade included, stays within
                          `max_direction_risk_percent` of the balance. A position whose stop is at
                          break-even or better risks 0; one without a stop is unbounded.

Checked twice: by the signal engine on the paper book (signals, our executions and the hand-opened
positions the execution worker reports), and by the execution service under its lock on the
broker's own positions, the guarantee when two orders race.
"""

import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import TF_DELTA, as_utc
from app.execution.base import BrokerPosition
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.sizing import XAUUSD

Kind = Literal["position", "external", "order", "signal"]
OPEN_EXECUTIONS = ("pending", "open", "partial")
# A signal counts while its paper trade is open, as in the paper account (app.signals.account).
OPEN_SIGNALS = ("active", "expired", "executed", "open", "partially_closed")
STATUS_KEY = "execution:status"  # app.execution.worker.STATUS_KEY (hand-opened positions)
_PRIORITY: dict[str, int] = {"position": 0, "external": 1, "order": 2, "signal": 3}
_EPSILON = Decimal("0.005")


@dataclass(frozen=True)
class Exposure:
    kind: Kind
    direction: str  # BUY | SELL
    risk: Decimal | None  # money lost at the stop, from the entry; None = no stop
    ref: str  # signal id or ticket
    strategy: str | None = None
    close_time: datetime | None = None  # signals: close of the bar that produced it
    executed: bool = True  # signals: False while no order was sent for it

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "direction": self.direction,
            "risk": float(self.risk) if self.risk is not None else None,
            "ref": self.ref,
            "strategy": self.strategy,
        }


@dataclass(frozen=True)
class Conflict:
    code: str
    against: tuple[Exposure, ...] = ()  # the opposite items (CONFLICT_*)
    detail: dict[str, Any] = field(default_factory=dict)  # JSON-safe (audit, signal detail)
    close_time: datetime | None = None  # of the new trade's bar (signal engine)

    @property
    def simultaneous(self) -> bool:
        """Every opposite item is an unsent signal from a bar closing at `close_time`."""
        at = self.close_time
        return (
            self.code == "CONFLICT_OPPOSITE"
            and bool(self.against)
            and at is not None
            and all(
                x.kind == "signal" and not x.executed and x.close_time == at for x in self.against
            )
        )


def position_risk(
    direction: str,
    entry: Decimal,
    stop: Decimal | None,
    lots: Decimal,
    value_per_lot: Decimal = XAUUSD.contract_size,
) -> Decimal | None:
    """Money lost if `stop` is hit, from `entry` (0 at break-even or better; None = no stop)."""
    if stop is None:
        return None
    sign = 1 if direction == "BUY" else -1
    return max(Decimal(0), sign * (entry - stop) * lots * value_per_lot)


def check(
    book: Iterable[Exposure],
    direction: str,
    risk: Decimal,
    *,
    balance: Decimal,
    max_direction_percent: float,
    close_time: datetime | None = None,
) -> Conflict | None:
    """Why a new `direction` trade risking `risk` may not open against `book`, or None."""
    items = list(book)
    opposite = sorted(
        (x for x in items if x.direction != direction), key=lambda x: _PRIORITY[x.kind]
    )
    if opposite:
        return Conflict(
            "CONFLICT_OPPOSITE",
            tuple(opposite),
            {"against": [x.to_dict() for x in opposite]},
            close_time,
        )
    if max_direction_percent <= 0:
        return None
    same = [x for x in items if x.direction == direction]
    cap = (balance * Decimal(str(max_direction_percent)) / 100).quantize(Decimal("0.01"))
    unbounded = [x for x in same if x.risk is None]
    open_risk = sum((x.risk for x in same if x.risk is not None), Decimal(0))
    # The cap stops stacking: one trade on its own is sized by the per-trade limits (which the
    # owner may lift for a small account, `min_lot_max_risk_percent`), not refused here.
    if unbounded or open_risk + risk > max(cap, risk) + _EPSILON:
        return Conflict(
            "EXPOSURE_DIRECTION_CAP",
            (),
            {
                "direction": direction,
                "open_risk": None if unbounded else float(open_risk),
                "new_risk": float(risk),
                "cap": float(cap),
                "max_direction_percent": max_direction_percent,
                "unbounded": [x.to_dict() for x in unbounded],
            },
        )
    return None


def describe(conflict: Conflict) -> str:
    """One line for the audit log and the refusal message."""
    if conflict.code == "EXPOSURE_DIRECTION_CAP":
        d = conflict.detail
        if d.get("unbounded"):
            return (
                f"a {d['direction']} position without a stop is open: unbounded risk on that side"
            )
        return (
            f"{d['direction']} risk {d['open_risk']:.2f} open + {d['new_risk']:.2f} new "
            f"> cap {d['cap']:.2f} ({d['max_direction_percent']}% of the balance)"
        )
    parts = [
        f"{x.kind} {x.direction}" + (f" ({x.strategy})" if x.strategy else "") + f" #{x.ref}"
        for x in conflict.against
    ]
    return "against the open " + ", ".join(parts)


def same_instrument(broker_symbol: str, symbol: str) -> bool:
    """A broker's name for `symbol`: XAUUSD, XAUUSD.e, XAUUSDm; GOLD for gold."""
    b, s = broker_symbol.upper(), symbol.upper()
    return b.startswith(s) or (s == "XAUUSD" and b.startswith("GOLD"))


def _signal_risk(s: Signal) -> Decimal | None:
    if s.risk_amount is None:
        return None
    stage = int((s.outcome_state or {}).get("stage", 0))
    return Decimal(0) if stage >= 1 else Decimal(str(s.risk_amount))  # after TP1: break-even


async def external_from_status(redis: Redis, symbol: str) -> list[Exposure]:
    """Hand-opened positions on `symbol` as the execution worker last reported them."""
    try:
        raw = await redis.get(STATUS_KEY)
        status = json.loads(raw) if raw else {}
    except Exception:  # a book without them; the execution check reads the broker itself
        return []
    out = []
    for p in status.get("external") or []:
        if not same_instrument(str(p.get("symbol", "")), symbol):
            continue
        stop = p.get("stop_loss")
        out.append(
            Exposure(
                "external",
                str(p.get("direction")),
                position_risk(
                    str(p.get("direction")),
                    Decimal(str(p.get("open_price"))),
                    Decimal(str(stop)) if stop is not None else None,
                    Decimal(str(p.get("lot", 0))),
                ),
                str(p.get("ticket")),
            )
        )
    return out


async def paper_book(
    session: AsyncSession, redis: Redis, symbol: str, *, paper: bool
) -> list[Exposure]:
    """What the signal engine sees: our open executions (one item per signal), the signals no
    order was sent for yet, and the positions opened by hand on the account.

    `paper` (signals-only mode): every open paper trade counts, as in the paper account. Else
    only real exposure does: a signal counts while it is active (about to be sent); one that
    expired unsent is not a position, however long its paper outcome is followed."""
    statuses = OPEN_SIGNALS if paper else ("active",)
    signals = (
        await session.scalars(
            select(Signal).where(
                Signal.symbol == symbol,
                Signal.status.in_(statuses),
                Signal.outcome == "pending",
                Signal.risk_amount.is_not(None),
            )
        )
    ).all()
    executions = (
        await session.scalars(
            select(Execution).where(
                Execution.symbol == symbol, Execution.status.in_(OPEN_EXECUTIONS)
            )
        )
    ).all()
    sent = set(
        (
            await session.scalars(
                select(Execution.signal_id).where(
                    Execution.signal_id.in_([s.id for s in signals] or [uuid.uuid4()])
                )
            )
        ).all()
    )
    book: list[Exposure] = []
    for e in executions:
        book.append(
            Exposure(
                "order" if e.status == "pending" else "position",
                e.side,
                Decimal(0)
                if e.stage >= 1
                else (Decimal(str(e.risk_amount)) if e.risk_amount is not None else None),
                str(e.signal_id),
            )
        )
    for s in signals:
        if s.id in sent:  # its execution is in the book, or it closed already
            continue
        book.append(
            Exposure(
                "signal",
                s.direction,
                _signal_risk(s),
                str(s.id),
                s.strategy,
                as_utc(s.candle_time) + TF_DELTA[s.timeframe],  # type: ignore[index]
                executed=s.status != "active",
            )
        )
    return book + await external_from_status(redis, symbol)


def live_book(
    ours: Sequence[BrokerPosition],
    external: Sequence[BrokerPosition],
    pending: Sequence[Execution],
    broker_symbol: str,
    value_per_lot: Decimal,
) -> list[Exposure]:
    """What the execution service sees under its lock: the broker's positions on the symbol,
    ours and hand-opened, and our orders not yet filled (resting, or a result still unknown)."""
    book = [
        Exposure(
            "position",
            p.side,
            position_risk(p.side, p.open_price, p.stop_loss, p.lots, value_per_lot),
            p.ticket,
        )
        for p in ours
        if p.symbol == broker_symbol
    ]
    tickets = {p.ticket for p in ours}
    book += [
        Exposure(
            "external",
            p.side,
            position_risk(p.side, p.open_price, p.stop_loss, p.lots, value_per_lot),
            p.ticket,
        )
        for p in external
        if p.symbol == broker_symbol
    ]
    book += [
        Exposure(
            "order",
            e.side,
            Decimal(str(e.risk_amount)) if e.risk_amount is not None else None,
            str(e.signal_id),
        )
        for e in pending
        if e.status == "pending" and (e.ticket is None or e.ticket not in tickets)
    ]
    return book


__all__ = [
    "Conflict",
    "Exposure",
    "check",
    "describe",
    "external_from_status",
    "live_book",
    "paper_book",
    "position_risk",
    "same_instrument",
]
