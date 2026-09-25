"""Broker execution interface (P5-T01). Adapters: app.execution.mt5 (real), app.execution.fake.

Every broker error is mapped to one of CODES so the service, the UI and Telegram speak one
language whatever the broker. Orders always carry their stop loss (FR-EXE-03): an adapter must
refuse an order without one.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

Side = Literal["BUY", "SELL"]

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


class BrokerExecution(ABC):
    name: str

    @abstractmethod
    async def connect(self) -> BrokerAccount: ...

    @abstractmethod
    async def account_info(self) -> BrokerAccount: ...

    @abstractmethod
    async def quote(self, symbol: str) -> Quote: ...

    @abstractmethod
    async def place_order(self, req: OrderRequest) -> OrderResult: ...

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
        """Net profit of a closed position (profit + commission + swap); None if unknown."""
