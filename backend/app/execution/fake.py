"""In-memory broker (P5-T01) for tests and chaos scenarios: prices are set by the test, resting
orders, stops and targets trigger on `set_price`, and failures can be injected per call."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from app.data.market_hours import server_date
from app.execution.base import (
    BrokerAccount,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
    BrokerPosition,
    OrderRequest,
    OrderResult,
    Quote,
    touched,
)
from app.risk.sizing import XAUUSD, SymbolSpec

CONTRACT = Decimal(100)


@dataclass
class _Pos:
    ticket: str
    req: OrderRequest
    lots: Decimal
    price: Decimal
    sl: Decimal | None
    tp: Decimal | None


@dataclass
class FakeBroker(BrokerExecution):
    name: str = "fake"
    balance: Decimal = Decimal(10_000)
    bid: float = 2000.0
    spread: float = 0.3
    connected: bool = True
    trade_allowed: bool = True
    demo: bool = True
    hedging: bool = True  # False: a netting account (one position per symbol)
    fail_next: list[str] = field(default_factory=list)  # BrokerError codes for the next orders
    fail_close: list[str] = field(default_factory=list)  # ... for the next closes
    fail_modify: list[str] = field(default_factory=list)  # ... for the next modifications
    spec: SymbolSpec = XAUUSD  # the contract the broker reports (sizing)
    orders: list[OrderRequest] = field(default_factory=list)
    open: dict[str, _Pos] = field(default_factory=dict)
    resting: dict[str, OrderRequest] = field(default_factory=dict)  # LIMIT/STOP orders
    closed_pnl: dict[str, Decimal] = field(default_factory=dict)
    days_traded: set[date] = field(default_factory=set)  # broker days a position was opened
    external: list[BrokerPosition] = field(default_factory=list)  # opened outside the platform
    _seq: int = 1000

    def _check(self) -> None:
        if not self.connected:
            raise BrokerError("BROKER_DISCONNECTED", "no connection to the broker")

    async def connect(self) -> BrokerAccount:
        self._check()
        return await self.account_info()

    async def account_info(self) -> BrokerAccount:
        self._check()
        floating = sum((self._profit(p, p.lots) for p in self.open.values()), Decimal(0))
        return BrokerAccount(
            login="1001",
            server="Fake-Demo",
            currency="USD",
            balance=self.balance,
            equity=self.balance + floating,
            free_margin=self.balance,
            trade_allowed=self.trade_allowed,
            demo=self.demo,
            hedging=self.hedging,
        )

    async def quote(self, symbol: str) -> Quote:
        self._check()
        return Quote(self.bid, round(self.bid + self.spread, 3), datetime.now(UTC))

    def _profit(self, p: _Pos, lots: Decimal) -> Decimal:
        exit_price = Decimal(str(self.bid if p.req.side == "BUY" else self.bid + self.spread))
        sign = 1 if p.req.side == "BUY" else -1
        return (sign * (exit_price - p.price) * CONTRACT * lots).quantize(Decimal("0.01"))

    async def place_order(self, req: OrderRequest) -> OrderResult:
        self._check()
        self.orders.append(req)
        if self.fail_next:
            code = self.fail_next.pop(0)
            raise BrokerError(code, f"injected {code}")
        if not self.trade_allowed:
            raise BrokerError("TRADE_DISABLED", "trading is disabled for this account")
        self._seq += 1
        ticket = str(self._seq)
        if req.kind != "MARKET":
            assert req.price is not None  # noqa: S101
            self.resting[ticket] = req
            return OrderResult(ticket, req.price, req.lots)
        price = Decimal(str(self.bid + self.spread if req.side == "BUY" else self.bid))
        self._fill(ticket, req, price)
        return OrderResult(ticket, price, req.lots)

    def _fill(self, ticket: str, req: OrderRequest, price: Decimal) -> None:
        self.open[ticket] = _Pos(ticket, req, req.lots, price, req.stop_loss, req.take_profit)
        self.days_traded.add(server_date(datetime.now(UTC)))

    async def pending_orders(self, symbol: str) -> list[BrokerOrder]:
        self._check()
        return [
            BrokerOrder(t, r.side, r.kind, r.price, r.lots, r.reference)  # type: ignore[arg-type]
            for t, r in self.resting.items()
        ]

    async def cancel_order(self, ticket: str) -> None:
        self._check()
        if self.resting.pop(ticket, None) is None:
            raise BrokerError("REJECTED", f"order {ticket} not found")

    async def modify(self, ticket: str, stop_loss: Decimal, take_profit: Decimal | None) -> None:
        self._check()
        if self.fail_modify:
            code = self.fail_modify.pop(0)
            raise BrokerError(code, f"injected {code}")
        p = self.open[ticket]
        p.sl, p.tp = stop_loss, take_profit

    async def close(self, ticket: str, lots: Decimal | None = None) -> OrderResult:
        self._check()
        if self.fail_close:
            code = self.fail_close.pop(0)
            raise BrokerError(code, f"injected {code}")
        p = self.open[ticket]
        amount = min(lots or p.lots, p.lots)
        profit = self._profit(p, amount)
        self.balance += profit
        self.closed_pnl[ticket] = self.closed_pnl.get(ticket, Decimal(0)) + profit
        p.lots -= amount
        if p.lots <= 0:
            del self.open[ticket]
        return OrderResult(ticket, Decimal(str(self.bid)), amount)

    async def positions(self, symbol: str) -> list[BrokerPosition]:
        self._check()
        return [
            BrokerPosition(
                p.ticket,
                p.req.symbol,
                p.req.side,
                p.lots,
                p.price,
                p.sl,
                p.tp,
                self._profit(p, p.lots),
                p.req.reference,
            )
            for p in self.open.values()
        ]

    async def realized_pnl(self, ticket: str) -> Decimal | None:
        return self.closed_pnl.get(ticket)

    async def symbol_spec(self, symbol: str) -> SymbolSpec:
        self._check()
        return self.spec

    async def exposure(self) -> tuple[Decimal | None, list[str]]:
        self._check()
        risk: Decimal | None = Decimal(0)
        for p in self.open.values():
            if p.sl is None or risk is None:
                risk = None
                continue
            buy = p.req.side == "BUY"
            now = Decimal(str(self.bid if buy else self.bid + self.spread))
            risk += max(Decimal(0), (now - p.sl if buy else p.sl - now) * CONTRACT * p.lots)
        return risk, list(self.open)

    async def external_positions(self) -> list[BrokerPosition]:
        self._check()
        return list(self.external)

    async def closed_pnl_since(self, start: datetime) -> Decimal:
        return sum(self.closed_pnl.values(), Decimal(0))  # a test runs within one day

    async def trading_days(self) -> set[date]:
        return set(self.days_traded)

    def set_price(self, bid: float) -> None:
        """Move the market; resting orders, the broker's own stops and targets fire like on a
        real server (a resting order fills at its price)."""
        self.bid = bid
        for ticket, req in list(self.resting.items()):
            assert req.price is not None  # noqa: S101
            if touched(req.side, req.kind, bid, bid + self.spread, float(req.price)):
                del self.resting[ticket]
                self._fill(ticket, req, req.price)
        for p in list(self.open.values()):
            buy = p.req.side == "BUY"
            exit_price = bid if buy else bid + self.spread
            hit_sl = p.sl is not None and (exit_price <= p.sl if buy else exit_price >= p.sl)
            hit_tp = p.tp is not None and (exit_price >= p.tp if buy else exit_price <= p.tp)
            if hit_sl or hit_tp:
                self.connected, was = True, self.connected
                self._close_now(p)
                self.connected = was

    def _close_now(self, p: _Pos) -> None:
        profit = self._profit(p, p.lots)
        self.balance += profit
        self.closed_pnl[p.ticket] = self.closed_pnl.get(p.ticket, Decimal(0)) + profit
        del self.open[p.ticket]
