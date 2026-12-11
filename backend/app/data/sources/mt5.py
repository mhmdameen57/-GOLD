"""MetaTrader 5 price feed (P1-T05, ADR 001).

The `MetaTrader5` package (Windows only) talks to a terminal running on the same machine. Its calls
are blocking, so they all run on one dedicated thread. MT5 reports times in the broker's server
clock as if it were UTC; brokers on the common NY+7 convention (UTC+2 winter / +3 summer) are
converted with `server_wall_to_utc`, brokers on a fixed offset (MT5_SERVER_UTC_OFFSET, e.g. 2)
by that many hours, and `connect()` refuses a broker whose clock differs, since misread times
would misalign every candle.

Ticks are read with `copy_ticks_from` from the last seen millisecond, so none are skipped between
polls; duplicates at the boundary millisecond are dropped.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from time import time as wall_clock
from typing import Any

import pandas as pd
import structlog

from app.data.market_hours import is_market_open, server_wall_to_utc, to_server_wall
from app.data.sources.base import LivePriceSource, PriceSource, Tick
from app.data.types import Candle, Timeframe

log = structlog.get_logger()

CLOCK_TOLERANCE = timedelta(minutes=15)  # server offsets differ by whole hours
# Symbols that still quote when gold has stopped (the clock check takes the newest tick).
CLOCK_REFERENCES = ("EURUSD", "USDJPY", "GBPUSD")
SUSPEND_THRESHOLD = 30.0  # s between polls: the process (or the machine) was paused
MAX_TICKS_PER_POLL = 50_000
# The account the feed is attached to, for the admin page (no credentials, only facts).
ACCOUNT_KEY = "mt5:account"
ACCOUNT_TTL = 180  # s: refreshed every minute; gone soon after the feed stops


class MT5Error(RuntimeError):
    """The terminal is unreachable, the login failed, or the broker is unsuitable."""


@dataclass(frozen=True)
class MT5Config:
    login: int
    password: str
    server: str
    symbol: str = "XAUUSD"
    path: str = ""
    auto_launch: bool = False  # False: never start the terminal, only attach to an open one
    utc_offset: float | None = None  # broker clock fixed at UTC+N; None = NY+7 (DST-aware)


def terminal_running(image: str = "terminal64.exe") -> bool:
    """Is an MT5 terminal process running? (Windows `tasklist`; True elsewhere / on error, so a
    failed check never blocks a connection.)"""
    import subprocess
    import sys

    if sys.platform != "win32":
        return True
    try:
        out = subprocess.run(  # noqa: S603 — fixed arguments, no user input
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return image.lower() in out.lower()


def server_ms_to_utc(ms: int, utc_offset: float | None = None) -> datetime:
    """MT5 time (milliseconds in the broker's server clock) → aware UTC. `utc_offset`: the
    broker's fixed clock in hours from UTC; None = the NY+7 convention."""
    naive = datetime(1970, 1, 1) + timedelta(milliseconds=int(ms))
    if utc_offset is not None:
        return (naive - timedelta(hours=utc_offset)).replace(tzinfo=UTC)
    return server_wall_to_utc(naive)


def utc_to_server_epoch(t: datetime, utc_offset: float | None = None) -> datetime:
    """Aware UTC → the "server clock as UTC" datetime MT5 expects as a query bound."""
    if utc_offset is not None:
        return t.astimezone(UTC) + timedelta(hours=utc_offset)
    wall: datetime = to_server_wall(pd.DatetimeIndex([t]))[0].to_pydatetime()
    return wall.replace(tzinfo=UTC)


class MT5Source(LivePriceSource, PriceSource):
    name = "mt5"
    native_timeframes: tuple[Timeframe, ...] = ("M1",)

    def __init__(
        self,
        config: MT5Config,
        *,
        poll_interval: float = 0.2,
        mt5_module: Any = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.config = config
        self.poll_interval = poll_interval
        self._mt5 = mt5_module
        self._now = now
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5")

    @property
    def mt5(self) -> Any:
        if self._mt5 is None:
            try:
                import MetaTrader5  # Windows-only optional dependency (uv sync --extra mt5)
            except ImportError as exc:  # pragma: no cover - depends on the platform
                raise MT5Error(
                    "The MetaTrader5 package is missing (Windows only): uv sync --extra mt5"
                ) from exc
            self._mt5 = MetaTrader5
        return self._mt5

    async def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._executor, partial(fn, *args, **kwargs))
        except ConnectionError as exc:  # the Linux bridge (app.mt5_bridge) is unreachable
            raise MT5Error(str(exc)) from exc

    async def _error(self, what: str) -> MT5Error:
        # last_error() in the executor too: over the bridge it is a network call, and the
        # package keeps the error of the thread that made the failed call.
        try:
            detail = await self._call(self.mt5.last_error)
        except MT5Error as exc:
            detail = str(exc)
        return MT5Error(f"{what}: {detail}")

    # --- Connection ------------------------------------------------------------------------

    async def connect(self) -> dict[str, Any]:
        """Log in, select the symbol and verify the broker clock. Returns the symbol spec."""
        c, mt5 = self.config, self.mt5
        if not c.auto_launch and not await self._call(terminal_running):
            # initialize() would start the terminal the user just closed: wait instead.
            raise MT5Error("MT5 terminal is closed; waiting for it to be opened")
        # Without a password, attach to the account the user logged in to and never switch it:
        # a login from here would pull the terminal away from the account in use.
        kwargs: dict[str, Any] = (
            {"login": c.login, "password": c.password, "server": c.server} if c.password else {}
        )
        if c.path:
            kwargs["path"] = c.path
        if not await self._call(mt5.initialize, **kwargs):
            raise await self._error("MT5 initialize failed")
        if not c.password:
            acc = await self._call(mt5.account_info)
            if acc is None or acc.login != c.login or (c.server and acc.server != c.server):
                found = f"{acc.login}@{acc.server}" if acc is not None else "no account"
                raise MT5Error(
                    f"terminal is logged in to {found}, expected {c.login}@{c.server}: "
                    "log in to that account in MT5"
                )
        if not await self._call(mt5.symbol_select, c.symbol, True):
            raise await self._error(f"symbol {c.symbol!r} not available")
        info = await self._call(mt5.symbol_info, c.symbol)
        if info is None:
            raise await self._error(f"no info for {c.symbol!r}")
        await self._check_clock()
        spec = {
            "symbol": c.symbol,
            "contract_size": float(info.trade_contract_size),
            "min_lot": float(info.volume_min),
            "max_lot": float(info.volume_max),
            "lot_step": float(info.volume_step),
            "digits": int(info.digits),
        }
        log.info("mt5_connected", server=c.server, **spec)
        return spec

    async def account_snapshot(self) -> dict[str, Any] | None:
        """Login, server, broker, type, balance and trading permission — never credentials."""
        mt5 = self.mt5
        acc = await self._call(mt5.account_info)
        if acc is None:
            return None
        return {
            "login": int(acc.login),
            "server": str(acc.server),
            "company": str(getattr(acc, "company", "") or ""),
            "currency": str(acc.currency),
            "balance": float(acc.balance),
            "equity": float(acc.equity),
            "leverage": int(acc.leverage),
            "demo": acc.trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", 0),
            "trade_allowed": bool(acc.trade_allowed),
            "at": datetime.now(UTC).isoformat(),
        }

    async def _freshest_tick(self) -> Any:
        """The newest tick among gold and a few forex majors. A broker can stop quoting one symbol
        before the others (gold late on a Friday, 2026-12-11): one old tick says nothing about
        the clock, and the majors quote until the weekly close."""
        best = await self._call(self.mt5.symbol_info_tick, self.config.symbol)
        for name in CLOCK_REFERENCES:
            if name == self.config.symbol:
                continue
            try:
                if not await self._call(self.mt5.symbol_select, name, True):
                    continue
                tick = await self._call(self.mt5.symbol_info_tick, name)
            except Exception as exc:  # a broker without the symbol: the others tell the time
                log.debug("mt5_clock_reference_unavailable", symbol=name, error=str(exc))
                continue
            if tick is not None and (best is None or int(tick.time_msc) > int(best.time_msc)):
                best = tick
        return best

    async def _check_clock(self) -> None:
        now = self._now()
        if not is_market_open(now):
            log.info("mt5_clock_check_skipped", reason="market closed")
            return
        tick = await self._freshest_tick()
        if tick is None:
            log.info("mt5_clock_check_skipped", reason="no tick")
            return
        offset = self.config.utc_offset
        tick_age_ok = abs(server_ms_to_utc(int(tick.time_msc), offset) - now) < CLOCK_TOLERANCE
        if not tick_age_ok:
            measured = (datetime.fromtimestamp(int(tick.time), UTC) - now).total_seconds() / 3600
            expected = (utc_to_server_epoch(now, offset) - now).total_seconds() / 3600
            convention = "MT5_SERVER_UTC_OFFSET" if offset is not None else "the NY+7 convention"
            raise MT5Error(
                f"broker clock is UTC{measured:+.1f}h, expected {convention} "
                f"(UTC{expected:+.0f}h now). Candles would be misaligned: set "
                f"MT5_SERVER_UTC_OFFSET={measured:.0f} if this broker keeps a fixed clock "
                "(see ADR 001). If the broker has simply stopped quoting (a holiday, the end of "
                "the week), this clears by itself when quotes return."
            )

    async def close(self) -> None:
        if self._mt5 is not None:
            await self._call(self.mt5.shutdown)

    async def server_time(self) -> datetime:
        return self._now()

    # --- History (gap filling) ---------------------------------------------------------------

    async def fetch_history(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        if timeframe != "M1":
            raise MT5Error("only M1 is fetched; higher timeframes are derived")
        rates = await self._call(
            self.mt5.copy_rates_range,
            symbol,
            self.mt5.TIMEFRAME_M1,
            utc_to_server_epoch(start, self.config.utc_offset),
            utc_to_server_epoch(end, self.config.utc_offset),
        )
        if rates is None:
            raise await self._error("copy_rates_range failed")
        now = self._now()
        out = []
        for r in rates:
            t = server_ms_to_utc(int(r["time"]) * 1000, self.config.utc_offset)
            if start <= t < end and t + timedelta(minutes=1) <= now:  # closed bars only
                out.append(
                    Candle(
                        t,
                        float(r["open"]),
                        float(r["high"]),
                        float(r["low"]),
                        float(r["close"]),
                        float(r["tick_volume"]),
                    )
                )
        return out

    async def forming_m1(self, symbol: str) -> Candle | None:
        """The M1 bar still forming now, to resume a live minute without losing its open."""
        rates = await self._call(self.mt5.copy_rates_from_pos, symbol, self.mt5.TIMEFRAME_M1, 0, 1)
        if rates is None or not len(rates):
            return None
        r = rates[-1]
        return Candle(
            server_ms_to_utc(int(r["time"]) * 1000, self.config.utc_offset),
            float(r["open"]),
            float(r["high"]),
            float(r["low"]),
            float(r["close"]),
            float(r["tick_volume"]),
        )

    # --- Live ticks --------------------------------------------------------------------------

    async def stream(self, symbol: str) -> AsyncIterator[Tick]:
        mt5 = self.mt5
        first = await self._call(mt5.symbol_info_tick, symbol)
        if first is None:
            raise await self._error("no tick")
        last_ms = int(first.time_msc)
        seen: set[tuple[int, float, float]] = set()
        bid = ask = 0.0
        # Wall clock too: the monotonic clock may not advance while Windows sleeps.
        last_poll = (monotonic(), wall_clock())
        while True:
            clocks = (monotonic(), wall_clock())
            paused = max(clocks[0] - last_poll[0], clocks[1] - last_poll[1])
            last_poll = clocks
            if paused > SUSPEND_THRESHOLD:
                # After sleep/hibernate the terminal may not have the missed ticks; reconnecting
                # refills the minutes from bar history instead.
                raise MT5Error(f"feed paused for {paused:.0f}s (machine asleep?), resyncing")
            ticks = await self._call(
                mt5.copy_ticks_from,
                symbol,
                datetime.fromtimestamp(last_ms / 1000, UTC),
                MAX_TICKS_PER_POLL,
                mt5.COPY_TICKS_ALL,
            )
            if ticks is None:
                raise await self._error("copy_ticks_from failed")
            for t in ticks:
                ms = int(t["time_msc"])
                key = (ms, float(t["bid"]), float(t["ask"]))
                if ms < last_ms or key in seen:
                    continue
                if ms > last_ms:
                    seen.clear()
                    last_ms = ms
                seen.add(key)
                # A tick may carry only one side (flags); keep the other from the last one.
                bid = key[1] or bid
                ask = key[2] or ask
                if bid > 0 and ask > 0:
                    yield Tick(server_ms_to_utc(ms, self.config.utc_offset), bid, ask)
            await asyncio.sleep(self.poll_interval)
