"""MetaTrader 5 execution adapter (P5-T02, ADR 001). Windows, next to a running terminal.

- Orders are market deals with SL (and TP) in the same request (FR-EXE-03), or LIMIT/STOP
  orders left resting with their SL/TP; in hedging mode the position keeps the order's ticket.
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
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from typing import Any

import structlog

from app.execution.base import (
    BrokerAccount,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
    BrokerPosition,
    OrderRequest,
    OrderResult,
    Quote,
)
from app.risk.sizing import SymbolSpec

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
NO_CHANGES = 10025  # a modification that sets the levels the position already has
UNSUPPORTED_FILLING = 10030
SYMBOL_EXPIRATION_SPECIFIED = 4  # symbol_info.expiration_mode flag: an order may carry a date


def server_epoch(t: datetime, utc_offset: float | None = None) -> int:
    """An aware time as the server's wall clock written as epoch seconds, the way MT5 reads an
    order's expiration and a history query. `utc_offset`: the broker's fixed clock in hours from
    UTC (MT5_SERVER_UTC_OFFSET); None = the NY+7 convention (E12)."""
    from app.data.sources.mt5 import utc_to_server_epoch

    return int(utc_to_server_epoch(t, utc_offset).timestamp())


def server_time_to_utc(seconds: int, utc_offset: float | None = None) -> datetime:
    """A time MT5 reports (server wall clock as epoch seconds) → aware UTC."""
    from app.data.sources.mt5 import server_ms_to_utc

    return server_ms_to_utc(int(seconds) * 1000, utc_offset)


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
        utc_offset: float | None = None,
    ) -> None:
        self.login, self.password, self.server, self.path = login, password, server, path
        self.auto_launch = auto_launch
        self.utc_offset = utc_offset  # the broker's clock (MT5_SERVER_UTC_OFFSET), None = NY+7
        self._digits: dict[str, int] = {}  # price decimals per symbol, for rounding (E13)
        self._mt5 = mt5_module
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5-exec")

    @property
    def mt5(self) -> Any:
        if self._mt5 is None:
            import MetaTrader5  # Windows-only optional dependency (uv sync --extra mt5)

            self._mt5 = MetaTrader5
        return self._mt5

    async def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        # No empty **kwargs: the executor would pass them on, and order_send then takes its
        # request for a stray positional ("Unnamed arguments not allowed") and sends nothing.
        call = partial(fn, *args, **kwargs) if kwargs else (lambda: fn(*args))
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._executor, call)
        except ConnectionError as exc:  # the Linux bridge (app.mt5_bridge) is unreachable
            raise BrokerError("BROKER_DISCONNECTED", str(exc)) from exc

    async def _fail(self, code: str, what: str) -> BrokerError:
        # last_error() in the executor too: over the bridge it is a network call, and the
        # package keeps the error of the thread that made the failed call.
        try:
            detail = await self._call(self.mt5.last_error)
        except BrokerError as exc:
            detail = exc.message
        return BrokerError(code, f"{what}: {detail}")

    # --- Connection / account -----------------------------------------------------------------

    async def connect(self) -> BrokerAccount:
        from app.data.sources.mt5 import terminal_running

        if not self.auto_launch and not await self._call(terminal_running):
            # Never start a terminal the user closed: wait for it to be reopened.
            raise BrokerError("BROKER_DISCONNECTED", "MT5 terminal is closed")
        # Without a password, attach to the account logged in in the terminal (its saved login,
        # app.broker_settings) and check it is the one configured: never trade on another.
        kwargs: dict[str, Any] = (
            {"login": self.login, "password": self.password, "server": self.server}
            if self.password
            else {}
        )
        if self.path:
            kwargs["path"] = self.path
        if not await self._call(self.mt5.initialize, **kwargs):
            raise await self._fail("BROKER_DISCONNECTED", "MT5 initialize failed")
        account = await self.account_info()
        if not self.password and (
            account.login != str(self.login) or (self.server and account.server != self.server)
        ):
            raise BrokerError(
                "BROKER_DISCONNECTED",
                f"terminal is logged in to {account.login}@{account.server}, expected "
                f"{self.login}@{self.server}: log in to that account in the terminal",
            )
        return account

    async def account_info(self) -> BrokerAccount:
        mt5 = self.mt5
        acc = await self._call(mt5.account_info)
        term = await self._call(mt5.terminal_info)
        if acc is None or term is None or not term.connected:
            raise await self._fail("BROKER_DISCONNECTED", "terminal not connected")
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
            raise await self._fail("BROKER_DISCONNECTED", "no quote")
        return Quote(float(t.bid), float(t.ask), server_time_to_utc(int(t.time), self.utc_offset))

    # --- Orders ---------------------------------------------------------------------------------

    async def _filling(self, symbol: str) -> int:
        mt5 = self.mt5
        info = await self._call(mt5.symbol_info, symbol)
        if info is None:
            raise await self._fail("REJECTED", f"unknown symbol {symbol}")
        flags = int(info.filling_mode)
        if flags & 1:  # SYMBOL_FILLING_FOK
            return int(mt5.ORDER_FILLING_FOK)
        if flags & 2:  # SYMBOL_FILLING_IOC
            return int(mt5.ORDER_FILLING_IOC)
        return int(mt5.ORDER_FILLING_RETURN)

    async def _send(self, request: dict[str, Any]) -> Any:
        try:
            result = await self._call(self.mt5.order_send, request)
        except BrokerError as exc:
            if exc.code != "BROKER_DISCONNECTED":
                raise
            # The bridge dropped while sending: the order may have reached the broker.
            raise BrokerError("UNKNOWN", f"order_send: {exc.message}") from exc
        if result is None:  # the terminal did not answer: the order may or may not exist
            raise await self._fail("UNKNOWN", "order_send returned no result")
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
        if req.kind != "MARKET":
            return await self._place_pending(req)
        mt5 = self.mt5
        info = await self._call(mt5.symbol_info, req.symbol)
        q = await self.quote(req.symbol)
        buy = req.side == "BUY"
        # Prices at the symbol's decimals (E13): a level with more digits than the symbol
        # allows is refused by some servers as an invalid price or stops.
        digits = int(info.digits) if info is not None else 2
        self._digits[req.symbol] = digits
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": req.symbol,
            "volume": float(req.lots),
            "type": mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
            "price": round(q.ask if buy else q.bid, digits),
            "sl": round(float(req.stop_loss), digits),
            "tp": round(float(req.take_profit), digits) if req.take_profit is not None else 0.0,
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

    async def _place_pending(self, req: OrderRequest) -> OrderResult:
        mt5 = self.mt5
        if req.price is None:
            raise BrokerError("REJECTED", f"a {req.kind} order needs a price")
        info = await self._call(mt5.symbol_info, req.symbol)
        if info is None:
            raise await self._fail("REJECTED", f"unknown symbol {req.symbol}")
        types = {
            ("BUY", "LIMIT"): mt5.ORDER_TYPE_BUY_LIMIT,
            ("SELL", "LIMIT"): mt5.ORDER_TYPE_SELL_LIMIT,
            ("BUY", "STOP"): mt5.ORDER_TYPE_BUY_STOP,
            ("SELL", "STOP"): mt5.ORDER_TYPE_SELL_STOP,
        }
        digits = int(info.digits)
        request: dict[str, Any] = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": req.symbol,
            "volume": float(req.lots),
            "type": types[(req.side, req.kind)],
            "price": round(float(req.price), digits),
            "sl": round(float(req.stop_loss), digits),
            "tp": round(float(req.take_profit), digits) if req.take_profit is not None else 0.0,
            "magic": MAGIC,
            "comment": req.reference,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": await self._filling(req.symbol),
        }
        # The broker expires it on its own (even while this machine sleeps) where the symbol
        # allows a date; otherwise it stays GTC and the monitor removes it on time.
        if req.expires_at is not None and int(info.expiration_mode) & SYMBOL_EXPIRATION_SPECIFIED:
            request |= {
                "type_time": mt5.ORDER_TIME_SPECIFIED,
                "expiration": server_epoch(req.expires_at, self.utc_offset),
            }
        try:
            result = await self._send(request)
        except BrokerError as exc:
            # Some servers take only RETURN for resting orders.
            if exc.details.get("retcode") != UNSUPPORTED_FILLING:
                raise
            request["type_filling"] = mt5.ORDER_FILLING_RETURN
            result = await self._send(request)
        ticket = str(result.order)
        log.info("mt5_pending_placed", ticket=ticket, side=req.side, kind=req.kind)
        return OrderResult(
            ticket,
            Decimal(str(request["price"])),
            req.lots,
            {"retcode": int(result.retcode), "request": request},
        )

    async def pending_orders(self, symbol: str) -> list[BrokerOrder]:
        mt5 = self.mt5
        found = await self._call(mt5.orders_get, symbol=symbol)
        if found is None:
            raise await self._fail("BROKER_DISCONNECTED", "orders_get failed")
        kinds = {
            mt5.ORDER_TYPE_BUY_LIMIT: ("BUY", "LIMIT"),
            mt5.ORDER_TYPE_SELL_LIMIT: ("SELL", "LIMIT"),
            mt5.ORDER_TYPE_BUY_STOP: ("BUY", "STOP"),
            mt5.ORDER_TYPE_SELL_STOP: ("SELL", "STOP"),
        }
        return [
            BrokerOrder(
                ticket=str(o.ticket),
                side=kinds[o.type][0],  # type: ignore[arg-type]
                kind=kinds[o.type][1],  # type: ignore[arg-type]
                price=Decimal(str(o.price_open)),
                lots=Decimal(str(o.volume_current)),
                reference=str(o.comment),
            )
            for o in found
            if int(o.magic) == MAGIC and o.type in kinds
        ]

    async def cancel_order(self, ticket: str) -> None:
        await self._send({"action": self.mt5.TRADE_ACTION_REMOVE, "order": int(ticket)})

    async def _position(self, ticket: str) -> Any:
        found = await self._call(self.mt5.positions_get, ticket=int(ticket))
        if not found:
            raise BrokerError("REJECTED", f"position {ticket} not found")
        return found[0]

    async def _symbol_digits(self, symbol: str) -> int:
        if symbol not in self._digits:
            info = await self._call(self.mt5.symbol_info, symbol)
            if info is None:
                raise await self._fail("REJECTED", f"unknown symbol {symbol}")
            self._digits[symbol] = int(info.digits)
        return self._digits[symbol]

    async def modify(self, ticket: str, stop_loss: Decimal, take_profit: Decimal | None) -> None:
        p = await self._position(ticket)
        digits = await self._symbol_digits(str(p.symbol))  # a trailed stop has many decimals
        try:
            await self._send(
                {
                    "action": self.mt5.TRADE_ACTION_SLTP,
                    "symbol": p.symbol,
                    "position": int(ticket),
                    "sl": round(float(stop_loss), digits),
                    "tp": round(float(take_profit), digits) if take_profit is not None else 0.0,
                    "magic": MAGIC,
                }
            )
        except BrokerError as exc:
            # The position already has these levels: nothing to do. Raising here would take
            # the whole worker down (the monitor treats a BrokerError as a lost connection).
            if exc.details.get("retcode") != NO_CHANGES:
                raise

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
            raise await self._fail("BROKER_DISCONNECTED", "positions_get failed")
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
        """None until the position is closed in the history: the deals that closed volume add up
        to the volume that opened it. Right after a stop-out the closing deal can lag; summing
        what is there then gave 0 (only the entry) or only the TP1 half, which was stored as the
        final P/L and hid the loss from the daily limit."""
        mt5 = self.mt5
        deals = await self._call(mt5.history_deals_get, position=int(ticket))
        if not deals:
            return None
        entry_in = getattr(mt5, "DEAL_ENTRY_IN", 0)
        exits = (getattr(mt5, "DEAL_ENTRY_OUT", 1), getattr(mt5, "DEAL_ENTRY_OUT_BY", 3))
        opened = sum((Decimal(str(d.volume)) for d in deals if d.entry == entry_in), Decimal(0))
        closed = sum((Decimal(str(d.volume)) for d in deals if d.entry in exits), Decimal(0))
        if opened <= 0 or closed < opened:
            return None  # still open, or the closing deal is not in the history yet
        total = sum(
            (
                Decimal(str(d.profit))
                + Decimal(str(d.commission))
                + Decimal(str(d.swap))
                + Decimal(str(getattr(d, "fee", 0)))
                for d in deals
            ),
            Decimal(0),
        )
        return total.quantize(Decimal("0.01"))

    async def position_traded(self, ticket: str) -> bool:
        return bool(await self._call(self.mt5.history_deals_get, position=int(ticket)))

    async def symbol_spec(self, symbol: str) -> SymbolSpec:
        """The broker's lot steps and what one lot is worth per 1.0 of price in the account
        currency, priced by the terminal itself (order_calc_profit), so a 1 or 10 oz contract or
        a EUR account is sized right."""
        mt5 = self.mt5
        info = await self._call(mt5.symbol_info, symbol)
        if info is None:
            raise await self._fail("REJECTED", f"unknown symbol {symbol}")
        q = await self.quote(symbol)
        value = await self._call(
            mt5.order_calc_profit, mt5.ORDER_TYPE_BUY, symbol, 1.0, q.ask, q.ask + 1.0
        )
        if value is None or value <= 0:
            raise await self._fail("REJECTED", f"cannot price {symbol} in the account currency")
        default = SymbolSpec()
        return SymbolSpec(
            contract_size=Decimal(str(value)).quantize(Decimal("0.000001")),
            lot_step=Decimal(str(info.volume_step)),
            min_lot=Decimal(str(info.volume_min)),
            max_lot=min(Decimal(str(info.volume_max)), default.max_lot),
        )

    async def exposure(self) -> tuple[Decimal | None, list[str]]:
        mt5 = self.mt5
        found = await self._call(mt5.positions_get)
        if found is None:
            raise await self._fail("BROKER_DISCONNECTED", "positions_get failed")
        risk: Decimal | None = Decimal(0)
        for p in found:
            # The broker prices the move from here to the stop (contract size, account currency).
            buy = p.type == mt5.POSITION_TYPE_BUY
            at_stop = (
                await self._call(
                    mt5.order_calc_profit,
                    mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
                    p.symbol,
                    p.volume,
                    p.price_current,
                    p.sl,
                )
                if p.sl
                else None
            )
            if at_stop is None or risk is None:
                risk = None
                continue
            risk += max(Decimal(0), -Decimal(str(at_stop)))
        return risk, [str(p.ticket) for p in found]

    async def external_positions(self) -> list[BrokerPosition]:
        mt5 = self.mt5
        found = await self._call(mt5.positions_get)
        if found is None:
            raise await self._fail("BROKER_DISCONNECTED", "positions_get failed")
        return [
            BrokerPosition(
                ticket=str(p.ticket),
                symbol=str(p.symbol),
                side="BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                lots=Decimal(str(p.volume)),
                open_price=Decimal(str(p.price_open)),
                stop_loss=Decimal(str(p.sl)) if p.sl else None,
                take_profit=Decimal(str(p.tp)) if p.tp else None,
                profit=Decimal(str(p.profit)) + Decimal(str(p.swap)),
                reference=str(p.comment),
                # Position times are the server's wall clock written as epoch seconds.
                opened_at=server_time_to_utc(int(p.time), self.utc_offset),
            )
            for p in found
            if int(p.magic) != MAGIC
        ]

    async def closed_pnl_since(self, start: datetime) -> Decimal:
        # Deal times are the server's wall clock as epoch seconds.
        since = server_epoch(start, self.utc_offset)
        mt5 = self.mt5
        deals = await self._call(
            mt5.history_deals_get, since - 86_400, int(datetime.now(UTC).timestamp()) + 172_800
        )
        if deals is None:
            raise await self._fail("BROKER_DISCONNECTED", "history_deals_get failed")
        total = sum(
            (
                Decimal(str(d.profit))
                + Decimal(str(d.commission))
                + Decimal(str(d.swap))
                + Decimal(str(getattr(d, "fee", 0)))
                for d in deals
                if d.time >= since and d.type in (mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL)
            ),
            Decimal(0),
        )
        return total.quantize(Decimal("0.01"))

    async def trading_days(self) -> set[date]:
        mt5 = self.mt5
        deals = await self._call(
            mt5.history_deals_get, 0, int(datetime.now(UTC).timestamp()) + 172_800
        )
        if deals is None:
            raise await self._fail("BROKER_DISCONNECTED", "history_deals_get failed")
        # Deal times are the server's wall clock written as epoch seconds: the date is the day.
        return {
            datetime.fromtimestamp(int(d.time), UTC).date()
            for d in deals
            if d.type in (mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL) and d.entry == mt5.DEAL_ENTRY_IN
        }

    async def shutdown(self) -> None:
        if self._mt5 is not None:
            await self._call(self.mt5.shutdown)
