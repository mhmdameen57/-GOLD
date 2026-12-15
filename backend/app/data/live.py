"""Live candle building (P1-T05) — broker-independent.

Ticks (from the broker adapter, or `ReplaySource` for demos/tests) → M1 candles → every higher
timeframe. When a candle closes it is stored and `candles.closed.<symbol>.<tf>` is published
(the signal engine listens). A clock (`on_clock`) closes candles on time even when no tick
arrives right after the boundary, so a signal never waits for the next tick.

Also maintained for other services: `market:last_tick:<symbol>` (watchdog), the live spread,
and throttled `price.tick` events for the browser.

    python -m app.data.live replay --from 2026-06-01 --to 2026-06-06 --speed 3600
    python -m app.data.live mt5          # real prices from a running MetaTrader 5 terminal
"""

import argparse
import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.events import candle_channel, publish
from app.data.repository import load_candles, upsert_candles
from app.data.resample import bucket_starts
from app.data.sources.base import LivePriceSource, Tick
from app.data.types import DERIVED_TIMEFRAMES, TF_DELTA, Candle, Timeframe
from app.data.watchdog import last_tick_key

if TYPE_CHECKING:
    from app.data.sources.mt5 import MT5Source

log = structlog.get_logger()

REPAIR_WINDOW = timedelta(days=3)  # re-fetched from the broker on every (re)connect
GAP_CHECK_INTERVAL = 300.0  # s between comparisons with the broker's M1 history
GAP_CHECK_WINDOW = timedelta(hours=3)
PRICE_EVENT_INTERVAL = 0.25  # s — at most 4 price.tick events per second (BUILD_PLAN §3.3)
CLOSE_GRACE = timedelta(seconds=2)  # wait this long past a boundary for late ticks


@dataclass
class _Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def add(self, price: float, volume: float = 1.0) -> None:
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.volume += volume

    def merge(self, c: Candle) -> None:
        self.high = max(self.high, c.high)
        self.low = min(self.low, c.low)
        self.close = c.close
        self.volume += c.volume

    def candle(self) -> Candle:
        return Candle(self.time, self.open, self.high, self.low, self.close, round(self.volume, 6))


def bucket_start(t: datetime, tf: Timeframe) -> datetime:
    start: datetime = bucket_starts(pd.DatetimeIndex([t]), tf)[0].to_pydatetime()
    return start


class LiveCandleBuilder:
    """Ticks → M1 → higher timeframes, stored and announced (`candles.closed`) as they close.

    Two tasks drive it: the tick loop and a 1-second clock that closes candles in quiet markets.
    Every public method holds one lock (R5): each awaits the database between reading and
    changing the bars, and interleaved they built an H1 from a single minute and wrote it over
    the complete one. A minute that is closed stays closed (E6): a late tick for it is dropped,
    and no candle is stored or announced twice."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        symbol: str = "XAUUSD",
        timeframes: tuple[Timeframe, ...] = DERIVED_TIMEFRAMES,
    ) -> None:
        self.sessions, self.redis, self.symbol = sessions, redis, symbol
        self.timeframes = timeframes
        self.m1: _Bar | None = None
        self.higher: dict[Timeframe, _Bar] = {}
        self._last_price_event = 0.0
        self._lock = asyncio.Lock()
        self._last_closed: dict[Timeframe, datetime] = {}  # newest closed candle per timeframe
        self.closed: list[tuple[Timeframe, datetime]] = []  # for tests / metrics
        self.late_ticks = 0  # dropped: their minute was already closed

    async def on_tick(self, tick: Tick) -> None:
        async with self._lock:
            await self._on_tick(tick)

    async def _on_tick(self, tick: Tick) -> None:
        minute = tick.time.replace(second=0, microsecond=0)
        if self._is_late(minute):
            # Stored and announced already (the clock closed it, or a newer minute began):
            # writing it again would replace a complete candle and repeat candles.closed.
            self.late_ticks += 1
            log.debug("late_tick_dropped", tick=tick.time.isoformat())
            return
        await self._on_clock(tick.time)  # close anything whose time is up
        price = tick.bid  # candles are BID prices, like the stored history
        if self.m1 is not None and minute > self.m1.time:
            await self._close_m1()  # first tick of a new minute closes the previous one
        if self.m1 is None:
            self.m1 = _Bar(minute, price, price, price, price)
        self.m1.add(price)  # volume = tick count

        await self.redis.set(last_tick_key(self.symbol), str(tick.time.timestamp()))
        await self.redis.set(f"market:spread:{self.symbol}", str(round(tick.ask - tick.bid, 3)))
        # Last quote for marking paper positions to market and closing them by hand (P4-T16).
        await self.redis.set(
            f"market:quote:{self.symbol}",
            json.dumps({"bid": tick.bid, "ask": tick.ask, "time": tick.time.timestamp()}),
        )
        now = time.monotonic()
        if now - self._last_price_event >= PRICE_EVENT_INTERVAL:
            self._last_price_event = now
            await publish(
                self.redis,
                "prices",
                "price.tick",
                {
                    "symbol": self.symbol,
                    "time": int(tick.time.timestamp()),
                    "price": round(tick.mid, 3),
                    "bid": tick.bid,
                    "ask": tick.ask,
                },
            )

    def _is_late(self, minute: datetime) -> bool:
        if self.m1 is not None:
            return minute < self.m1.time
        last = self._last_closed.get("M1")
        return last is not None and minute <= last

    async def on_clock(self, now: datetime) -> None:
        async with self._lock:
            await self._on_clock(now)

    async def _on_clock(self, now: datetime) -> None:
        """Close candles whose end + grace has passed, even if no new tick arrived.

        M1 goes first so its minute is merged into the higher bars before they are closed."""
        if self.m1 is not None and now >= self.m1.time + TF_DELTA["M1"] + CLOSE_GRACE:
            await self._close_m1()
        for tf, bar in list(self.higher.items()):
            if now >= bar.time + TF_DELTA[tf] + CLOSE_GRACE:
                await self._close(tf, bar)
                self.higher.pop(tf, None)

    async def resume(self, now: datetime, forming: Candle | None = None) -> None:
        """Continue the buckets in progress after a (re)start instead of opening them afresh:
        each higher bar is rebuilt from the stored M1 of its bucket, and the forming minute is
        taken from the feed's own bar so its open is not lost."""
        async with self._lock:
            await self._resume(now, forming)

    async def _resume(self, now: datetime, forming: Candle | None) -> None:
        starts = {tf: bucket_start(now, tf) for tf in self.timeframes}
        minute = now.replace(second=0, microsecond=0)
        async with self.sessions() as s:
            stored = await load_candles(s, self.symbol, "M1", min(starts.values()), minute)
        self.higher = {}
        for tf, start in starts.items():
            bar: _Bar | None = None
            for c in stored:
                if c.time < start:
                    continue
                if bar is None:
                    bar = _Bar(start, c.open, c.high, c.low, c.close, c.volume)
                else:
                    bar.merge(c)
            if bar is not None:
                self.higher[tf] = bar
        if forming is not None and forming.time == minute:
            self.m1 = _Bar(
                forming.time, forming.open, forming.high, forming.low, forming.close, forming.volume
            )

    async def flush(self) -> None:
        """Close everything (end of replay / shutdown)."""
        async with self._lock:
            if self.m1 is not None:
                await self._close_m1()
            for tf, bar in list(self.higher.items()):
                await self._close(tf, bar)
            self.higher.clear()

    async def _close_m1(self) -> None:
        assert self.m1 is not None  # noqa: S101
        candle = self.m1.candle()
        self.m1 = None
        if not self._first_close("M1", candle.time):
            return
        await self._store("M1", candle)
        for tf in self.timeframes:
            start = bucket_start(candle.time, tf)
            bar = self.higher.get(tf)
            if bar is not None and bar.time != start:  # a new bucket began: the old one is done
                await self._close(tf, bar)
                bar = None
            if bar is None:
                bar = _Bar(start, candle.open, candle.high, candle.low, candle.close, candle.volume)
                self.higher[tf] = bar
            else:
                bar.merge(candle)
            if candle.time + TF_DELTA["M1"] >= start + TF_DELTA[tf]:  # last minute of the bucket
                await self._close(tf, bar)
                self.higher.pop(tf, None)
        await self._publish_closed("M1", candle.time)

    def _first_close(self, tf: Timeframe, candle_time: datetime) -> bool:
        """Record a close; False when this candle (or a newer one) was closed already."""
        last = self._last_closed.get(tf)
        if last is not None and candle_time <= last:
            log.warning("candle_closed_twice", timeframe=tf, time=candle_time.isoformat())
            return False
        self._last_closed[tf] = candle_time
        return True

    async def _close(self, tf: Timeframe, bar: _Bar) -> None:
        if not self._first_close(tf, bar.time):
            return
        await self._store(tf, bar.candle())
        await self._publish_closed(tf, bar.time)

    async def _store(self, tf: Timeframe, candle: Candle) -> None:
        async with self.sessions() as s:
            await upsert_candles(s, self.symbol, tf, [candle], update=True)
            await s.commit()

    async def _publish_closed(self, tf: Timeframe, candle_time: datetime) -> None:
        self.closed.append((tf, candle_time))
        payload = {
            "symbol": self.symbol,
            "timeframe": tf,
            "time": candle_time.isoformat(),
            "published_at": time.time(),
        }
        await self.redis.publish(candle_channel(self.symbol, tf), json.dumps(payload))


class ReplaySource(LivePriceSource):
    """Re-plays stored M1 history as ticks (open → low/high → close each minute).

    `speed` = simulated seconds per real second (3600 → one hour of market per second).
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        start: datetime,
        end: datetime,
        speed: float = 3600.0,
        spread: float = 0.30,
    ) -> None:
        self.sessions, self.start, self.end = sessions, start, end
        self.speed, self.spread = speed, spread

    async def server_time(self) -> datetime:
        return datetime.now(UTC)

    async def stream(self, symbol: str) -> AsyncIterator[Tick]:
        cursor = self.start
        prev_sim: datetime | None = None
        while cursor < self.end:
            upper = min(cursor + timedelta(days=2), self.end)
            async with self.sessions() as s:
                candles = await load_candles(s, symbol, "M1", cursor, upper)
            for c in candles:
                bull = c.close >= c.open
                path = (
                    [c.open, c.low, c.high, c.close] if bull else [c.open, c.high, c.low, c.close]
                )
                for offset, price in zip((0, 15, 30, 59), path, strict=True):
                    sim = c.time + timedelta(seconds=offset)
                    if prev_sim is not None and self.speed > 0:
                        await asyncio.sleep(max(0.0, (sim - prev_sim).total_seconds() / self.speed))
                    prev_sim = sim
                    yield Tick(sim, round(price, 3), round(price + self.spread, 3))
            cursor = upper


async def run(
    source: LivePriceSource, builder: LiveCandleBuilder, symbol: str, *, wall_clock: bool = True
) -> None:
    """Feed ticks into the builder. For a real feed (`wall_clock`), a 1-second clock also closes
    candles on time during quiet markets; a replay drives time from its own ticks."""

    async def clock() -> None:
        while True:
            await asyncio.sleep(1)
            await builder.on_clock(datetime.now(UTC))

    ticker = asyncio.create_task(clock()) if wall_clock else None
    try:
        async for tick in source.stream(symbol):
            await builder.on_tick(tick)
    finally:
        if ticker:
            ticker.cancel()
    await builder.flush()


async def backfill(
    source: "MT5Source",
    sessions: async_sessionmaker[AsyncSession],
    symbol: str,
    feed_symbol: str,
    now: datetime,
    *,
    max_days: int = 30,
    repair: timedelta = REPAIR_WINDOW,
) -> int:
    """Rewrite M1 from the broker for the last `repair` window (holes left while the machine
    slept or the terminal lost its connection) and for any longer gap since the last stored
    candle, then re-derive the higher timeframes. Returns the number of M1 bars written."""
    from app.data.importer import rebuild_timeframes
    from app.data.repository import last_candle_time

    async with sessions() as s:
        last = await last_candle_time(s, symbol, "M1")
    tail = (last + TF_DELTA["M1"]) if last else now - timedelta(days=max_days)
    start = max(min(tail, now - repair), now - timedelta(days=max_days))
    written = 0
    cursor = start
    while cursor < now:  # a week at a time keeps each MT5 request small
        upper = min(cursor + timedelta(days=7), now)
        candles = await source.fetch_history(feed_symbol, "M1", cursor, upper)
        if candles:
            async with sessions() as s:
                await upsert_candles(s, symbol, "M1", candles, update=True)
                await s.commit()
            written += len(candles)
        cursor = upper
    if written:
        await rebuild_timeframes(sessions, symbol, start, now)
    log.info("mt5_backfill", start=start.isoformat(), bars=written)
    return written


async def missing_minutes(
    source: "MT5Source",
    sessions: async_sessionmaker[AsyncSession],
    symbol: str,
    feed_symbol: str,
    now: datetime,
    window: timedelta = GAP_CHECK_WINDOW,
) -> list[datetime]:
    """Closed M1 bars the broker has but we did not store (ignores the minutes still settling)."""
    settled = now - timedelta(minutes=3)
    broker = await source.fetch_history(feed_symbol, "M1", now - window, settled)
    async with sessions() as s:
        stored = {c.time for c in await load_candles(s, symbol, "M1", now - window, settled)}
    return [c.time for c in broker if c.time not in stored]


async def publish_account(source: "MT5Source", redis: Redis, every: float = 60.0) -> None:
    """Keep the attached account's facts (no credentials) in Redis for the admin page. A
    failure here is logged and retried; it never stops the price feed."""
    from app.data.sources.mt5 import ACCOUNT_KEY, ACCOUNT_TTL

    while True:
        try:
            snap = await source.account_snapshot()
            if snap is not None:
                await redis.set(ACCOUNT_KEY, json.dumps(snap), ex=ACCOUNT_TTL)
        except Exception as exc:  # informational only: never stop the price feed
            log.warning("mt5_account_snapshot_failed", error=str(exc))
        await asyncio.sleep(every)


class AccountChangedError(Exception):
    """The broker account was saved again from the admin page: reconnect with it."""


async def run_mt5(symbol: str) -> None:
    """Live MT5 feed with gap filling and automatic reconnection (5 s → 60 s backoff). The
    account is read at every connection (app.broker_settings: the admin page's, else .env's),
    and a save from the admin page reconnects at once with the new one."""
    from app.broker_settings import load_profile, profile_version, set_feed_error, wait_for_change
    from app.config import get_settings
    from app.data.sources.mt5 import MT5Config, MT5Error, MT5Source
    from app.db import get_sessionmaker
    from app.redis_client import get_redis

    settings = get_settings()
    sessions, redis = get_sessionmaker(), get_redis()
    delay = 5.0
    while True:
        version = await profile_version(redis)
        try:
            async with sessions() as s:
                profile = await load_profile(s)
        except Exception:
            # R6: Postgres restarting must not end the price process: try again.
            log.exception("mt5_account_unreadable", retry_in=delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
            continue
        if not profile.configured:
            log.warning("mt5_no_account", hint="set the broker account on the admin page")
            await set_feed_error(redis, "no broker account configured")
            await wait_for_change(redis, version)
            continue
        # Without a password the feed attaches to the account logged in in the terminal.
        config = MT5Config(
            login=int(profile.login or 0),
            password=profile.password,
            server=profile.server,
            symbol=profile.symbol,
            path=settings.mt5_path,
            auto_launch=settings.mt5_auto_launch,
            utc_offset=profile.utc_offset,
        )
        # Linux: the terminal under Wine in the `mt5` container, over its bridge.
        bridge = None
        if settings.mt5_bridge:
            from app.mt5_bridge import BridgeModule

            bridge = BridgeModule(settings.mt5_bridge, token=settings.mt5_bridge_token)
        source = MT5Source(config, mt5_module=bridge)
        builder = LiveCandleBuilder(sessions, redis, symbol)

        async def changed(v: str = version) -> None:
            await wait_for_change(redis, v)
            raise AccountChangedError

        watching = asyncio.create_task(changed())
        try:
            # A save while connect() waits on the terminal (an unknown server can hold it for
            # minutes) must not wait for it: race the two.
            connecting = asyncio.create_task(source.connect())
            await asyncio.wait({connecting, watching}, return_when=asyncio.FIRST_COMPLETED)
            if not connecting.done():
                connecting.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await connecting
                watching.result()  # raises AccountChangedError
            connecting.result()  # re-raise a failed connection
            await set_feed_error(redis, None)
            now = datetime.now(UTC)
            await backfill(source, sessions, symbol, config.symbol, now)
            await builder.resume(now, await source.forming_m1(config.symbol))
            delay = 5.0

            async def guard(src: MT5Source = source, feed_symbol: str = config.symbol) -> None:
                # Holes can appear without any error (terminal offline, machine asleep):
                # compare with the broker regularly and resync through a reconnect.
                while True:
                    await asyncio.sleep(GAP_CHECK_INTERVAL)
                    holes = await missing_minutes(
                        src, sessions, symbol, feed_symbol, datetime.now(UTC)
                    )
                    if holes:
                        raise MT5Error(f"{len(holes)} M1 bars missing since {holes[0]:%H:%M}")

            feed = asyncio.create_task(run(source, builder, config.symbol))
            watcher = asyncio.create_task(guard())
            account = asyncio.create_task(publish_account(source, redis))
            done, pending = await asyncio.wait(
                {feed, watcher, account, watching}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                task.result()  # re-raise MT5Error (or anything else) from the finished task
        except AccountChangedError:
            log.info("mt5_account_changed", previous=profile.label)
            delay = 0.0  # reconnect at once with the new account
        except MT5Error as exc:
            log.error("mt5_feed_error", error=str(exc), retry_in=delay)
            await set_feed_error(redis, str(exc))
        except Exception:
            # R6: a Postgres or Redis restart (or a bug) used to end the price process, and
            # nothing restarted it. Start over instead; the backfill closes any hole.
            log.exception("mt5_feed_crashed", retry_in=delay)
        finally:
            watching.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watching
            with contextlib.suppress(Exception):  # closing a lost bridge must not escape
                await source.close()
        await asyncio.sleep(delay)
        delay = min(max(delay, 2.5) * 2, 60.0)


async def _main(argv: list[str]) -> int:
    from app.db import dispose_engine, get_sessionmaker
    from app.redis_client import close_redis, get_redis

    parser = argparse.ArgumentParser(prog="python -m app.data.live")
    sub = parser.add_subparsers(dest="source", required=True)
    rp = sub.add_parser("replay", help="replay stored history as a live feed")
    rp.add_argument("--from", dest="start", required=True)
    rp.add_argument("--to", dest="end", required=True)
    rp.add_argument("--speed", type=float, default=3600.0)
    sub.add_parser(
        "mt5", help="real prices from MetaTrader 5 (Windows, or the mt5 container via MT5_BRIDGE)"
    )
    parser.add_argument("--symbol", default="XAUUSD", help="symbol name in our database")
    args = parser.parse_args(argv)

    if args.source == "mt5":
        try:
            await run_mt5(args.symbol)
        finally:
            await dispose_engine()
            await close_redis()
        return 0

    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(args.end).replace(tzinfo=UTC)
    builder = LiveCandleBuilder(get_sessionmaker(), get_redis(), args.symbol)
    source = ReplaySource(get_sessionmaker(), start, end, args.speed)
    t0 = time.perf_counter()
    await run(source, builder, args.symbol, wall_clock=False)
    print(
        f"Replayed {start:%Y-%m-%d} → {end:%Y-%m-%d}: {len(builder.closed):,} candles closed "
        f"in {time.perf_counter() - t0:.0f}s"
    )
    await dispose_engine()
    await close_redis()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
