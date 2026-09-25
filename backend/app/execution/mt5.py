"""MetaTrader 5 execution adapter (P5-T02, ADR 001). Windows, next to a running terminal.

- Orders are market deals with SL (and TP) in the same request (FR-EXE-03).
- Every order carries MAGIC and a comment "g:<signal id prefix>", so reconciliation can find
  our positions and ignore the ones the user opened by hand.
- MT5 return codes are mapped to app.execution.base.CODES; a missing result (None) is UNKNOWN,
  never "failed", because the order may have reached the server: reconcile before retrying.
- Needs the MASTER password (MT5_TRADING_PASSWORD). The investor password used for prices is
  read-only: with it every order returns TRADE_DISABLED.
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any

import structlog

from app.execution.base import (
    BrokerAccount,
    BrokerError,
    BrokerExecution,
    BrokerPosition,
    OrderRequest,
    OrderResult,
    Quote,
)

log = structlog.get_logger()

MAGIC = 20260925  # identifies orders opened by this platform
COMMENT_PREFIX = "g:"

RETCODES: dict[int, str] = {
    10004: "PRICE_CHANGED",  # requote
    10006: "REJECTED",
    10007: "REJECTED",  # cancelled by trader
    10011: "REJECTED",  # processing error
    10012: "UNKNOWN",  # timeout: the order may exist
    10013: "REJECTED",  # invalid request
    10014: "INVALID_VOLUME",
    10015: "PRICE_CHANGED",  # invalid price
    10016: "INVALID_STOPS",
    10017: "TRADE_DISABLED",
    10018: "MARKET_CLOSED",
    10019: "NO_MONEY",
    10020: "PRICE_CHANGED",
    10021: "PRICE_CHANGED",  # off quotes
    10024: "REJECTED",  # too many requests
    10026: "TRADE_DISABLED",  # autotrading disabled by the server
    10027: "TRADE_DISABLED",  # autotrading disabled in the terminal
    10030: "REJECTED",  # unsupported filling mode
    10031: "BROKER_DISCONNECTED",
}
DONE = (10008, 10009, 10010)  # placed, done, done partially


def reference_of(signal_id: str) -> str:
    return COMMENT_PREFIX + signal_id.replace("-", "")[:24]


class MT5Broker(BrokerExecution):
    name = "mt5"

    def __init__(
        self,
        login: int,
        password: str,
        server: str,
        *,
        path: str = "",
        auto_launch: bool = False,
        mt5_module: Any = None,
    ) -> None:
        self.login, self.password, self.server, self.path = login, password, server, path
        self.auto_launch = auto_launch
        self._mt5 = mt5_module
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5-exec")

    @property
    def mt5(self) -> Any:
        if self._mt5 is None:
            import MetaTrader5  # Windows-only optional dependency (uv sync --extra mt5)

            self._mt5 = MetaTrader5
        return self._mt5

    async def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, partial(fn, *args, **kwargs))

    def _fail(self, code: str, what: str) -> BrokerError:
        return BrokerError(code, f"{what}: {self.mt5.last_error()}")

    # --- Connection / account -----------------------------------------------------------------

    async def connect(self) -> BrokerAccount:
        from app.data.sources.mt5 import terminal_running

        if not self.auto_launch and not await self._call(terminal_running):
            # Never start a terminal the user closed: wait for it to be reopened.
            raise BrokerError("BROKER_DISCONNECTED", "MT5 terminal is closed")
        kwargs: dict[str, Any] = {
            "login": self.login,
            "password": self.password,
            "server": self.server,
        }
        if self.path:
            kwargs["path"] = self.path
        if not await self._call(self.mt5.initialize, **kwargs):
            raise self._fail("BROKER_DISCONNECTED", "MT5 initialize failed")
        return await self.account_info()

    async def account_info(self) -> BrokerAccount:
        mt5 = self.mt5
        acc = await self._call(mt5.account_info)
        term = await self._call(mt5.terminal_info)
        if acc is None or term is None or not term.connected:
            raise self._fail("BROKER_DISCONNECTED", "terminal not connected")
        return BrokerAccount(
            login=str(acc.login),
            server=str(acc.server),
            currency=str(acc.currency),
            balance=Decimal(str(acc.balance)),
            equity=Decimal(str(acc.equity)),
            free_margin=Decimal(str(acc.margin_free)),
            # Both the account (not investor) and the terminal ("Algo Trading" on) must allow it.
            trade_allowed=bool(acc.trade_allowed and acc.trade_expert and term.trade_allowed),
            demo=acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO,
            hedging=acc.margin_mode == mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
        )

    async def quote(self, symbol: str) -> Quote:
        t = await self._call(self.mt5.symbol_info_tick, symbol)
        if t is None:
            raise self._fail("BROKER_DISCONNECTED", "no quote")
        return Quote(float(t.bid), float(t.ask), datetime.fromtimestamp(int(t.time), UTC))

    # --- Orders ---------------------------------------------------------------------------------

    async def _filling(self, symbol: str) -> int:
        mt5 = self.mt5
        info = await self._call(mt5.symbol_info, symbol)
        if info is None:
            raise self._fail("REJECTED", f"unknown symbol {symbol}")
        flags = int(info.filling_mode)
        if flags & 1:  # SYMBOL_FILLING_FOK
            return int(mt5.ORDER_FILLING_FOK)
        if flags & 2:  # SYMBOL_FILLING_IOC
            return int(mt5.ORDER_FILLING_IOC)
        return int(mt5.ORDER_FILLING_RETURN)

    async def _send(self, request: dict[str, Any]) -> Any:
        result = await self._call(self.mt5.order_send, request)
        if result is None:  # the terminal did not answer: the order may or may not exist
            raise self._fail("UNKNOWN", "order_send returned no result")
        if result.retcode not in DONE:
            code = RETCODES.get(int(result.retcode), "REJECTED")
            raise BrokerError(
                code,
                f"retcode {result.retcode}: {result.comment}",
                {"retcode": int(result.retcode), "comment": str(result.comment)},
            )
        return result

    async def place_order(self, req: OrderRequest) -> OrderResult:
        if req.stop_loss is None or req.stop_loss <= 0:
            raise BrokerError("INVALID_STOPS", "every order must carry a stop loss")
        mt5 = self.mt5
        info = await self._call(mt5.symbol_info, req.symbol)
        q = await self.quote(req.symbol)
        buy = req.side == "BUY"
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": req.symbol,
            "volume": float(req.lots),
            "type": mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
            "price": q.ask if buy else q.bid,
            "sl": float(req.stop_loss),
            "tp": float(req.take_profit) if req.take_profit is not None else 0.0,
            "deviation": max(1, int(req.max_deviation / float(info.point))) if info else 20,
            "magic": MAGIC,
            "comment": req.reference,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": await self._filling(req.symbol),
        }
        result = await self._send(request)
        ticket = str(result.order)  # a new position's ticket equals its opening order's
        log.info("mt5_order_done", ticket=ticket, side=req.side, lots=float(req.lots))
        return OrderResult(
            ticket,
            Decimal(str(result.price)),
            Decimal(str(result.volume)),
            {"retcode": int(result.retcode), "deal": int(result.deal), "request": request},
        )

    async def _position(self, ticket: str) -> Any:
        found = await self._call(self.mt5.positions_get, ticket=int(ticket))
        if not found:
            raise BrokerError("REJECTED", f"position {ticket} not found")
        return found[0]

    async def modify(self, ticket: str, stop_loss: Decimal, take_profit: Decimal | None) -> None:
        p = await self._position(ticket)
        await self._send(
            {
                "action": self.mt5.TRADE_ACTION_SLTP,
                "symbol": p.symbol,
                "position": int(ticket),
                "sl": float(stop_loss),
                "tp": float(take_profit) if take_profit is not None else 0.0,
                "magic": MAGIC,
            }
        )

    async def close(self, ticket: str, lots: Decimal | None = None) -> OrderResult:
        mt5 = self.mt5
        p = await self._position(ticket)
        q = await self.quote(p.symbol)
        long = p.type == mt5.POSITION_TYPE_BUY
        volume = float(min(lots, Decimal(str(p.volume))) if lots else p.volume)
        result = await self._send(
            {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": p.symbol,
                "position": int(ticket),
                "volume": volume,
                "type": mt5.ORDER_TYPE_SELL if long else mt5.ORDER_TYPE_BUY,
                "price": q.bid if long else q.ask,
                "deviation": 50,
                "magic": MAGIC,
                "comment": str(p.comment)[:31],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": await self._filling(p.symbol),
            }
        )
        return OrderResult(ticket, Decimal(str(result.price)), Decimal(str(result.volume)))

    async def positions(self, symbol: str) -> list[BrokerPosition]:
        mt5 = self.mt5
        found = await self._call(mt5.positions_get, symbol=symbol)
        if found is None:
            raise self._fail("BROKER_DISCONNECTED", "positions_get failed")
        return [
            BrokerPosition(
                ticket=str(p.ticket),
                symbol=str(p.symbol),
                side="BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                lots=Decimal(str(p.volume)),
                open_price=Decimal(str(p.price_open)),
                stop_loss=Decimal(str(p.sl)) if p.sl else None,
                take_profit=Decimal(str(p.tp)) if p.tp else None,
                profit=Decimal(str(p.profit)),
                reference=str(p.comment),
            )
            for p in found
            if int(p.magic) == MAGIC
        ]

    async def realized_pnl(self, ticket: str) -> Decimal | None:
        deals = await self._call(self.mt5.history_deals_get, position=int(ticket))
        if not deals:
            return None
        total = sum(
            Decimal(str(d.profit)) + Decimal(str(d.commission)) + Decimal(str(d.swap))
            for d in deals
        ) + Decimal(0)
        return total.quantize(Decimal("0.01"))

    async def shutdown(self) -> None:
        if self._mt5 is not None:
            await self._call(self.mt5.shutdown)
