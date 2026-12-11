"""MT5 source against a fake terminal: server-clock conversion, clock check, history, tick
de-duplication, and resuming the buckets in progress after a restart."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import fakeredis
import numpy as np
import pytest

from app.data.live import LiveCandleBuilder
from app.data.repository import load_candles, upsert_candles
from app.data.sources.mt5 import (
    MT5Config,
    MT5Error,
    MT5Source,
    server_ms_to_utc,
    utc_to_server_epoch,
)
from app.data.types import Candle

# Wednesday in New York summer time: server clock = UTC+3.
NOW = datetime(2026, 9, 23, 10, 30, 20, tzinfo=UTC)
SERVER_OFFSET_MS = 3 * 3600 * 1000


def server_ms(t: datetime) -> int:
    return int(t.timestamp() * 1000) + SERVER_OFFSET_MS


TICK_DTYPE = [("time_msc", "i8"), ("bid", "f8"), ("ask", "f8")]
RATE_DTYPE = [
    ("time", "i8"),
    ("open", "f8"),
    ("high", "f8"),
    ("low", "f8"),
    ("close", "f8"),
    ("tick_volume", "i8"),
]


class FakeMT5:
    TIMEFRAME_M1 = 1
    COPY_TICKS_ALL = -1

    def __init__(self, clock_offset_ms: int = SERVER_OFFSET_MS) -> None:
        self.offset = clock_offset_ms
        self.ticks: list[tuple[int, float, float]] = []
        self.rates: list[tuple[int, float, float, float, float, int]] = []
        self.login_ok = True
        self.shutdowns = 0
        self.initialized = 0

    def initialize(self, **kwargs: object) -> bool:
        self.initialized += 1
        self.init_kwargs = kwargs
        return self.login_ok

    def account_info(self) -> SimpleNamespace:
        return SimpleNamespace(login=self.account[0], server=self.account[1])

    account = (1, "Demo")

    def last_error(self) -> tuple[int, str]:
        return (-6, "Authorization failed")

    def symbol_select(self, symbol: str, _: bool) -> bool:
        return symbol == "XAUUSD"

    def symbol_info(self, _: str) -> SimpleNamespace:
        return SimpleNamespace(
            trade_contract_size=100.0, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2
        )

    def symbol_info_tick(self, _: str) -> SimpleNamespace:
        ms = int(NOW.timestamp() * 1000) + self.offset
        return SimpleNamespace(time=ms // 1000, time_msc=ms, bid=2000.0, ask=2000.3)

    def copy_ticks_from(self, _: str, start: datetime, count: int, __: int) -> np.ndarray:
        start_ms = int(start.timestamp() * 1000)
        rows = [t for t in self.ticks if t[0] >= start_ms][:count]
        return np.array(rows, dtype=TICK_DTYPE)

    def copy_rates_range(self, _: str, __: int, start: datetime, end: datetime) -> np.ndarray:
        lo, hi = int(start.timestamp()), int(end.timestamp())
        return np.array([r for r in self.rates if lo <= r[0] < hi], dtype=RATE_DTYPE)

    def copy_rates_from_pos(self, _: str, __: int, ___: int, count: int) -> np.ndarray:
        return np.array(self.rates[-count:], dtype=RATE_DTYPE)

    def shutdown(self) -> None:
        self.shutdowns += 1


def source(fake: FakeMT5) -> MT5Source:
    return MT5Source(
        # auto_launch: skip the "is the terminal open?" check, there is no terminal in tests
        MT5Config(login=1, password="x", server="Demo", auto_launch=True),
        poll_interval=0.01,
        mt5_module=fake,
        now=lambda: NOW,
    )


def test_server_clock_conversion_follows_new_york_dst() -> None:
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    assert server_ms_to_utc(int(summer.timestamp() * 1000) + 3 * 3600_000) == summer
    assert server_ms_to_utc(int(winter.timestamp() * 1000) + 2 * 3600_000) == winter
    assert utc_to_server_epoch(summer) == summer + timedelta(hours=3)
    assert utc_to_server_epoch(winter) == winter + timedelta(hours=2)


def test_fixed_offset_broker_clock_ignores_dst() -> None:
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    for t in (summer, winter):
        assert server_ms_to_utc(int(t.timestamp() * 1000) + 2 * 3600_000, 2) == t
        assert utc_to_server_epoch(t, 2) == t + timedelta(hours=2)


async def test_connect_returns_spec_and_rejects_bad_login_or_clock() -> None:
    spec = await source(FakeMT5()).connect()
    assert spec["contract_size"] == 100.0 and spec["min_lot"] == 0.01

    bad_login = FakeMT5()
    bad_login.login_ok = False
    with pytest.raises(MT5Error, match="Authorization failed"):
        await source(bad_login).connect()

    utc_broker = FakeMT5(clock_offset_ms=0)  # a broker on plain UTC would shift every candle
    with pytest.raises(MT5Error, match="NY\\+7"):
        await source(utc_broker).connect()


async def test_a_stale_gold_tick_is_checked_against_fresher_symbols() -> None:
    # 21:46 UTC on a Friday the broker had stopped quoting gold 48 minutes earlier, so its last
    # tick looked like a UTC+1.2 h clock (2026-12-11). The majors still quote: the newest tick
    # decides. With every symbol stale the check still refuses (a wrong clock looks the same).
    class GoldStopped(FakeMT5):
        def symbol_select(self, symbol: str, _: bool) -> bool:
            return symbol in ("XAUUSD", "EURUSD", "USDJPY", "GBPUSD")

        def symbol_info_tick(self, symbol: str) -> SimpleNamespace:
            tick = super().symbol_info_tick(symbol)
            if symbol == "XAUUSD":
                ms = tick.time_msc - 48 * 60_000
                tick = SimpleNamespace(time=ms // 1000, time_msc=ms, bid=tick.bid, ask=tick.ask)
            return tick

    assert (await source(GoldStopped()).connect())["symbol"] == "XAUUSD"
    with pytest.raises(MT5Error, match="stopped quoting"):
        await source(FakeMT5(clock_offset_ms=SERVER_OFFSET_MS - 48 * 60_000)).connect()


async def test_without_a_password_it_attaches_and_never_switches_the_account() -> None:
    def attach(fake: FakeMT5) -> MT5Source:
        config = MT5Config(login=1, password="", server="Demo", auto_launch=True)
        return MT5Source(config, poll_interval=0.01, mt5_module=fake, now=lambda: NOW)

    fake = FakeMT5()
    assert (await attach(fake).connect())["symbol"] == "XAUUSD"
    assert "login" not in fake.init_kwargs  # no login from here: the terminal keeps its account

    other = FakeMT5()
    other.account = (2, "Other-Real")
    with pytest.raises(MT5Error, match="logged in to 2@Other-Real"):
        await attach(other).connect()

    with_password = FakeMT5()
    await source(with_password).connect()
    assert with_password.init_kwargs["login"] == 1  # an explicit password still logs in


async def test_history_converts_times_and_keeps_only_closed_bars() -> None:
    fake = FakeMT5()
    for minute in range(27, 31):  # 10:27 … 10:30 UTC (10:30 still forming at NOW)
        t = NOW.replace(minute=minute, second=0)
        fake.rates.append((server_ms(t) // 1000, 2000.0, 2001.0, 1999.0, 2000.5, 42))
    bars = await source(fake).fetch_history(
        "XAUUSD", "M1", NOW - timedelta(minutes=5), NOW + timedelta(minutes=1)
    )
    assert [b.time.minute for b in bars] == [27, 28, 29]
    assert bars[0].time.tzinfo is UTC and bars[0].volume == 42
    forming = await source(fake).forming_m1("XAUUSD")
    assert forming is not None and forming.time == NOW.replace(second=0)


async def test_stream_yields_new_ticks_once_and_fills_a_missing_side() -> None:
    fake = FakeMT5()
    base = server_ms(NOW)
    fake.ticks = [
        (base, 2000.0, 2000.3),  # the current tick: emitted once so the quote is known at once
        (base + 150, 2000.2, 2000.5),
        (base + 150, 2000.2, 2000.5),  # duplicate at the boundary millisecond
        (base + 300, 0.0, 2000.6),  # ask-only update keeps the last bid
    ]
    src = source(fake)
    got = []

    async def consume() -> None:
        async for tick in src.stream("XAUUSD"):
            got.append(tick)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    fake.ticks.append((base + 900, 2001.0, 2001.3))  # arrives on a later poll
    await asyncio.sleep(0.1)
    task.cancel()
    assert [(t.bid, t.ask) for t in got] == [
        (2000.0, 2000.3),
        (2000.2, 2000.5),
        (2000.2, 2000.6),
        (2001.0, 2001.3),
    ]
    assert got[1].time == NOW + timedelta(milliseconds=150)


async def test_resume_continues_the_buckets_in_progress(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    hour = NOW.replace(minute=0, second=0)
    stored = [
        Candle(hour + timedelta(minutes=i), 2000 + i, 2000.5 + i, 1999.5 + i, 2000 + i, 10)
        for i in range(30)
    ]
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", stored)
        await s.commit()
    builder = LiveCandleBuilder(sessions, redis, "XAUUSD", timeframes=("H1",))
    forming = Candle(NOW.replace(second=0), 2030, 2031, 2029, 2030.5, 5)
    await builder.resume(NOW, forming)
    assert builder.higher["H1"].open == 2000  # the true open of the hour, not the first live tick
    assert builder.higher["H1"].high == 2029.5
    assert builder.m1 is not None and builder.m1.open == 2030

    await builder.flush()
    async with sessions() as s:
        [h1] = await load_candles(s, "XAUUSD", "H1", hour, hour + timedelta(hours=1))
    assert h1.open == 2000 and h1.close == 2030.5 and h1.high == 2031
    await redis.aclose()


# --- Holes (machine asleep / terminal offline) -------------------------------------------------


def _broker_minutes(fake: FakeMT5, start: datetime, count: int) -> list[Candle]:
    out = []
    for i in range(count):
        t = start + timedelta(minutes=i)
        fake.rates.append((server_ms(t) // 1000, 2000.0 + i, 2000.5 + i, 1999.5 + i, 2000.2 + i, 3))
        out.append(Candle(t, 2000.0 + i, 2000.5 + i, 1999.5 + i, 2000.2 + i, 3))
    return out


async def test_backfill_repairs_a_hole_behind_the_last_candle(sessions) -> None:  # type: ignore[no-untyped-def]
    from app.data.live import backfill, missing_minutes

    fake = FakeMT5()
    start = NOW.replace(second=0) - timedelta(minutes=120)
    bars = _broker_minutes(fake, start, 120)
    stored = bars[:20] + bars[100:]  # 80 minutes lost while the machine slept
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", stored)
        await s.commit()
    src = source(fake)

    holes = await missing_minutes(src, sessions, "XAUUSD", "XAUUSD", NOW)
    assert holes[0] == bars[20].time and len(holes) == 80

    await backfill(src, sessions, "XAUUSD", "XAUUSD", NOW)
    assert await missing_minutes(src, sessions, "XAUUSD", "XAUUSD", NOW) == []
    async with sessions() as s:
        h1 = await load_candles(s, "XAUUSD", "H1", start, NOW)
    assert h1 and h1[0].volume > 0  # higher timeframes re-derived from the repaired minutes


async def test_stream_detects_a_pause_and_asks_for_a_resync(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.data.sources.mt5 as mod

    clock = [1000.0]
    monkeypatch.setattr(mod, "monotonic", lambda: clock[0])  # the module's clocks only
    monkeypatch.setattr(mod, "wall_clock", lambda: clock[0])
    src = source(FakeMT5())
    stream = src.stream("XAUUSD")
    task = asyncio.ensure_future(stream.__anext__())
    await asyncio.sleep(0.05)  # a few quiet polls
    clock[0] += 3600  # the machine slept for an hour
    with pytest.raises(MT5Error, match="paused"):
        await asyncio.wait_for(task, 1)


async def test_closed_terminal_is_never_started(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.data.sources.mt5 as mt5_source

    fake = FakeMT5()
    src = MT5Source(
        MT5Config(login=1, password="x", server="Demo"), mt5_module=fake, now=lambda: NOW
    )
    monkeypatch.setattr(mt5_source, "terminal_running", lambda: False)
    with pytest.raises(MT5Error, match="closed"):
        await src.connect()
    assert fake.initialized == 0  # initialize() would have launched the terminal
    monkeypatch.setattr(mt5_source, "terminal_running", lambda: True)
    assert (await src.connect())["symbol"] == "XAUUSD"  # attaches once it is open again


async def test_account_snapshot_has_facts_and_no_credentials() -> None:
    fake = FakeMT5()
    fake.account_info = lambda: SimpleNamespace(  # type: ignore[method-assign]
        login=16240950,
        server="Headway-Real",
        company="Jarocel (Pty) Ltd",
        currency="USD",
        balance=11.39,
        equity=11.39,
        leverage=2000,
        trade_mode=2,
        trade_allowed=True,
    )
    fake.ACCOUNT_TRADE_MODE_DEMO = 0  # type: ignore[attr-defined]
    snap = await source(fake).account_snapshot()
    assert snap is not None
    assert snap["login"] == 16240950 and snap["demo"] is False and snap["balance"] == 11.39
    assert not {"password", "investor"} & set(snap)
