"""Broker execution interface (P5-T01). Adapters: app.execution.mt5 (real), app.execution.fake.

Every broker error is mapped to one of CODES so the service, the UI and Telegram speak one
language whatever the broker. Orders always carry their stop loss (FR-EXE-03): an adapter must
refuse an order without one.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from app.risk.sizing import XAUUSD, SymbolSpec

Side = Literal["BUY", "SELL"]
OrderKind = Literal["MARKET", "LIMIT", "STOP"]

CODES = (
    "BROKER_DISCONNECTED",  # terminal/connection down: nothing was sent, safe to retry later
    "TRADE_DISABLED",  # account/symbol/terminal does not allow trading (e.g. investor password)
    "MARKET_CLOSED",
    "INVALID_STOPS",  # stop/target too close or on the wrong side
    "INVALID_VOLUME",
    "NO_MONEY",
    "PRICE_CHANGED",  # requote / price moved beyond the allowed deviation
    "REJECTED",  # any other refusal by the broker
    "UNKNOWN",  # result unknown (timeout): MUST be reconciled before any retry
)


class BrokerError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.details = code, message, details or {}


@dataclass(frozen=True)
class BrokerAccount:
    login: str
    server: str
    currency: str
    balance: Decimal
    equity: Decimal
    free_margin: Decimal
    trade_allowed: bool
    demo: bool
    hedging: bool  # True: several positions per symbol, each closable by ticket

    @property
    def label(self) -> str:
        return f"{self.login}@{self.server}"


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    time: datetime


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: Side
    lots: Decimal
    stop_loss: Decimal
    take_profit: Decimal | None
    reference: str  # our id (signal), stored with the order: reconciliation finds it again
    max_deviation: float  # price units the fill may differ from the quote
    # LIMIT / STOP: an order resting at the broker at `price` until filled or `expires_at`
    # (the broker's own expiry where the symbol allows one; the monitor cancels it anyway).
    kind: OrderKind = "MARKET"
    price: Decimal | None = None
    expires_at: datetime | None = None


def touched(side: str, kind: str, bid: float, ask: float, level: float) -> bool:
    """A LIMIT/STOP order at `level` fills at this quote: a buy at the ask (LIMIT at or below
    the level, STOP at or above it), a sell at the bid (LIMIT at or above, STOP at or below)."""
    buy = side == "BUY"
    price = ask if buy else bid
    below = price <= level
    above = price >= level
    return (below if buy else above) if kind == "LIMIT" else (above if buy else below)


@dataclass(frozen=True)
class BrokerOrder:
    """A pending (LIMIT/STOP) order resting at the broker."""

    ticket: str
    side: Side
    kind: OrderKind
    price: Decimal
    lots: Decimal
    reference: str


@dataclass(frozen=True)
class OrderResult:
    ticket: str
    price: Decimal
    lots: Decimal
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BrokerPosition:
    ticket: str
    symbol: str
    side: Side
    lots: Decimal
    open_price: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    profit: Decimal
    reference: str  # what we attached to the order ("" for positions opened by hand)
    opened_at: datetime | None = None


class BrokerExecution(ABC):
    name: str

    @abstractmethod
    async def connect(self) -> BrokerAccount: ...

    @abstractmethod
    async def account_info(self) -> BrokerAccount: ...

    @abstractmethod
    async def quote(self, symbol: str) -> Quote: ...

    @abstractmethod
    async def place_order(self, req: OrderRequest) -> OrderResult:
        """A market deal, or a LIMIT/STOP order left resting (its ticket becomes the position's
        when it fills; price and lots are then the order's)."""

    @abstractmethod
    async def pending_orders(self, symbol: str) -> list[BrokerOrder]:
        """LIMIT/STOP orders opened by this platform that are still resting."""

    @abstractmethod
    async def cancel_order(self, ticket: str) -> None:
        """Remove a resting order."""

    @abstractmethod
    async def modify(
        self, ticket: str, stop_loss: Decimal, take_profit: Decimal | None
    ) -> None: ...

    @abstractmethod
    async def close(self, ticket: str, lots: Decimal | None = None) -> OrderResult:
        """Close the position (or `lots` of it) at market."""

    @abstractmethod
    async def positions(self, symbol: str) -> list[BrokerPosition]:
        """Open positions opened by this platform (orders we tagged)."""

    @abstractmethod
    async def realized_pnl(self, ticket: str) -> Decimal | None:
        """Net profit of a closed position (profit + commission + swap); None if unknown —
        including while the closing deal has not reached the history: a partial sum would be
        recorded as the final P/L and never corrected."""

    @abstractmethod
    async def exposure(self) -> tuple[Decimal | None, list[str]]:
        """Every open position on the account — any symbol, ours or opened by hand: the money
        lost if all hit their stops (None when one has no stop) and their tickets."""

    @abstractmethod
    async def external_positions(self) -> list[BrokerPosition]:
        """Open positions on the account that this platform did not open (by hand, another
        robot) — any symbol. Shown to the user, never managed."""

    @abstractmethod
    async def closed_pnl_since(self, start: datetime) -> Decimal:
        """Net P/L of every trade deal on the account since `start` (deposits excluded)."""

    @abstractmethod
    async def trading_days(self) -> set[date]:
        """Broker days (server time) on which a position was opened on the account."""

    async def symbol_spec(self, symbol: str) -> SymbolSpec:
        """Lot size, steps and the money one lot makes per 1.0 of price, in the account
        currency. Positions are sized on it. Default: XAUUSD, 100 oz, USD account."""
        return XAUUSD

    async def position_traded(self, ticket: str) -> bool:
        """True when the broker's history has any deal for this position (it filled), even if the
        closing deal has not reached the history yet."""
        return await self.realized_pnl(ticket) is not None
