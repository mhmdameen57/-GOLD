"""Price source interfaces (P1-T02). Broker adapters implement both; history-only feeds
(Dukascopy, CSV files) implement PriceSource only."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from app.data.types import Candle, Timeframe


@dataclass(frozen=True, slots=True)
class Tick:
    time: datetime  # aware UTC
    bid: float
    ask: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


class PriceSource(ABC):
    name: str
    native_timeframes: tuple[Timeframe, ...]

    @abstractmethod
    async def fetch_history(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        """Closed candles with start <= time < end, oldest first, UTC."""


class LivePriceSource(ABC):
    """Implemented by the broker adapter chosen in ADR 001 (P1-T05)."""

    @abstractmethod
    def stream(self, symbol: str) -> AsyncIterator[Tick]: ...

    @abstractmethod
    async def server_time(self) -> datetime: ...
