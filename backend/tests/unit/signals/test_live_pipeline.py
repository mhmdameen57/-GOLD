"""Live candle builder, replay feed, engine worker and end-to-end latency (P1-T05, P3-T14)."""

import json
import statistics
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from app.core.events import candle_channel
from app.data.live import LiveCandleBuilder, ReplaySource, run
from app.data.repository import load_candles, upsert_candles
from app.data.resample import candles_to_frame, frame_to_candles, resample
from app.data.sources.base import Tick
from app.data.watchdog import last_tick_key
from app.signals.worker import EngineWorker
from tests.unit.backtest.test_strategies_walkforward import london_day
from tests.unit.data.helpers import dukascopy_day
from tests.unit.signals.conftest import configure

T = datetime(2024, 1, 3, 10, 0, tzinfo=UTC)


def tick(t: datetime, bid: float) -> Tick:
    return Tick(t, bid, bid + 0.3)


async def test_ticks_build_m1_and_close_on_the_next_minute(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=("M5",))
    for s, price in ((0, 100.0), (20, 101.0), (40, 99.5), (59, 100.5)):
        await b.on_tick(tick(T + timedelta(seconds=s), price))
    assert b.closed == []
    await b.on_tick(tick(T + timedelta(minutes=1, seconds=1), 100.7))
    assert b.closed == [("M1", T)]
    async with sessions() as s:
        [m1] = await load_candles(s, "XAUUSD", "M1", T, T + timedelta(minutes=1))
    assert (m1.open, m1.high, m1.low, m1.close, m1.volume) == (100.0, 101.0, 99.5, 100.5, 4)
    assert (
        float(await redis.get(last_tick_key("XAUUSD")))
        == (T + timedelta(minutes=1, seconds=1)).timestamp()
    )
    assert await redis.get("market:spread:XAUUSD") == "0.3"


async def test_clock_closes_candles_without_new_ticks(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=("M5",))
    await b.on_tick(
        tick(T + timedelta(minutes=4, seconds=10), 100.0)
    )  # last minute of the M5 bucket
    await b.on_clock(T + timedelta(minutes=5, seconds=1))  # within grace: nothing yet
    assert b.closed == []
    await b.on_clock(T + timedelta(minutes=5, seconds=2))
    assert b.closed == [
        ("M5", T),
        ("M1", T + timedelta(minutes=4)),
    ]  # M5 closes with its last minute


async def test_higher_bar_closes_on_clock_when_its_last_minute_is_missing(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=("M5",))
    await b.on_tick(tick(T + timedelta(minutes=1, seconds=5), 100.0))  # no ticks after minute 1
    await b.on_clock(T + timedelta(minutes=2, seconds=5))
    assert b.closed == [("M1", T + timedelta(minutes=1))]
    await b.on_clock(T + timedelta(minutes=5, seconds=2))
    assert b.closed[-1] == ("M5", T)


async def test_price_events_are_throttled(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=())
    for i in range(20):
        await b.on_tick(tick(T + timedelta(milliseconds=10 * i), 100 + i / 100))
    ticks = [e for e in await events() if e["type"] == "price.tick"]
    assert 1 <= len(ticks) <= 2  # 20 ticks in a few ms → at most one per 250 ms
    assert ticks[0]["data"]["price"] == pytest.approx(100.15)


async def test_replaying_a_real_day_rebuilds_identical_candles(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """Ticks → builder must reproduce the stored history exactly (M1 and aggregated H1)."""
    day = dukascopy_day(date(2024, 1, 3))
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", day)
        await s.commit()
    pubsub = redis.pubsub()
    await pubsub.subscribe(candle_channel("XAUUSD", "H1"))
    await pubsub.get_message(timeout=0.1)

    b = LiveCandleBuilder(sessions, redis, timeframes=("H1",))
    source = ReplaySource(
        sessions, datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC), speed=0
    )
    await run(source, b, "XAUUSD", wall_clock=False)

    assert sum(1 for tf, _ in b.closed if tf == "M1") == len(day) == 1380
    async with sessions() as s:
        rebuilt_m1 = await load_candles(
            s, "XAUUSD", "M1", day[0].time, day[-1].time + timedelta(minutes=1)
        )
        live_h1 = await load_candles(
            s, "XAUUSD", "H1", day[0].time, day[-1].time + timedelta(hours=1)
        )
    assert [(c.open, c.high, c.low, c.close) for c in rebuilt_m1] == [
        (c.open, c.high, c.low, c.close) for c in day
    ]
    expected_h1 = frame_to_candles(resample(candles_to_frame(day), "H1"))
    assert [(c.time, c.open, c.high, c.low, c.close) for c in live_h1] == [
        (c.time, c.open, c.high, c.low, c.close) for c in expected_h1
    ]
    messages = []
    while (m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)) is not None:
        messages.append(json.loads(m["data"]))
    assert len(messages) == 23 and all("published_at" in m for m in messages)


async def test_worker_end_to_end_latency(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    """NFR-01 / P3-T14: candle close published → signal published, p95 < 5 s.

    200 consecutive M15 closes are handled; the breakout bar must produce the signal."""
    frames = london_day()
    async with sessions() as s:
        for tf, df in frames.items():
            await upsert_candles(s, "XAUUSD", tf, frame_to_candles(df))
        await s.commit()
    await configure(sessions, london_breakout=True, trend_pullback=False)
    async with sessions() as s:
        from app.models.signals import StrategyConfig

        (await s.get(StrategyConfig, "london_breakout")).params = {}  # type: ignore[union-attr]
        await s.commit()

    worker = EngineWorker(sessions, redis)
    durations = []
    signal = None
    bars = frames["M15"].index[-200:]
    for t in bars:
        t0 = time.perf_counter()
        out = await worker.handle(
            {"timeframe": "M15", "time": t.isoformat(), "published_at": time.time()}
        )
        durations.append(time.perf_counter() - t0)
        signal = signal or out
    p95 = statistics.quantiles(durations, n=20)[-1]
    assert p95 < 5.0, f"p95 {p95:.3f}s"
    assert signal is not None and signal["candle_time"] == "2024-01-31T07:30:00+00:00"
    assert len(worker.latencies_ms) == 1 and worker.latencies_ms[0] < 5000
    assert any(e["type"] == "signal.created" for e in await events())


# --- M1-T15 (R5) and M1-T01 (E6): one lock, and a closed minute stays closed ------------------


async def test_clock_and_tick_at_the_hour_do_not_corrupt_h1(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """R5: the clock closed 10:59 and waited on the database; a tick at 11:00 then closed H1
    and dropped it, and the clock rebuilt H1 from 10:59 alone and wrote it over the full hour."""
    import asyncio

    b = LiveCandleBuilder(sessions, redis, timeframes=("H1",))
    for t, price in ((T + timedelta(seconds=5), 100.0), (T + timedelta(minutes=30), 110.0)):
        await b.on_tick(tick(t, price))
    await b.on_tick(tick(T + timedelta(minutes=59, seconds=30), 105.0))
    store = b._store

    async def slow_store(tf, candle):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0.02)  # a database write: the other task runs meanwhile
        await store(tf, candle)

    b._store = slow_store  # type: ignore[method-assign]
    hour = T + timedelta(hours=1)
    await asyncio.gather(
        b.on_clock(hour + timedelta(seconds=2)),
        b.on_tick(tick(hour + timedelta(seconds=3), 106.0)),
    )
    async with sessions() as s:
        [h1] = await load_candles(s, "XAUUSD", "H1", T, hour)
    assert (h1.open, h1.high, h1.close) == (100.0, 110.0, 105.0)  # the whole hour
    assert [c for c in b.closed if c[0] == "H1"] == [("H1", T)]  # announced once


async def test_a_late_tick_for_a_closed_minute_is_dropped(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=("M5",))
    await b.on_tick(tick(T + timedelta(seconds=10), 100.0))
    await b.on_clock(T + timedelta(minutes=1, seconds=2))  # the clock closes 10:00
    assert b.closed == [("M1", T)]
    await b.on_tick(tick(T + timedelta(seconds=50), 90.0))  # 10:00 again, too late
    assert b.late_ticks == 1 and b.m1 is None and b.closed == [("M1", T)]
    async with sessions() as s:
        [m1] = await load_candles(s, "XAUUSD", "M1", T, T + timedelta(minutes=1))
    assert (m1.low, m1.close) == (100.0, 100.0)  # not rewritten with the late price
    assert (
        float(await redis.get(last_tick_key("XAUUSD"))) == (T + timedelta(seconds=10)).timestamp()
    )

    await b.on_tick(tick(T + timedelta(minutes=2, seconds=1), 101.0))
    await b.on_tick(tick(T + timedelta(minutes=1, seconds=59), 95.0))  # older than the forming bar
    assert b.late_ticks == 2 and b.m1 is not None and b.m1.low == 101.0


async def test_a_candle_is_never_closed_twice(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    b = LiveCandleBuilder(sessions, redis, timeframes=("M5",))
    await b.on_tick(tick(T + timedelta(minutes=4, seconds=10), 100.0))
    await b.on_clock(T + timedelta(minutes=5, seconds=2))
    closed = list(b.closed)
    await b._close("M5", b.higher.get("M5") or _bar(T))  # a stray second close of 10:00 M5
    assert b.closed == closed


# --- M1-T03: candles missed while the engine was down ------------------------------------------


async def _london_breakout_ready(sessions) -> None:  # type: ignore[no-untyped-def]
    frames = london_day()
    async with sessions() as s:
        for tf, df in frames.items():
            await upsert_candles(s, "XAUUSD", tf, frame_to_candles(df))
        await s.commit()
    await configure(sessions, london_breakout=True, trend_pullback=False)
    async with sessions() as s:
        from app.models.signals import StrategyConfig

        (await s.get(StrategyConfig, "london_breakout")).params = {}  # type: ignore[union-attr]
        await s.commit()


async def _signal_at(sessions, candle_time: datetime):  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from app.models.signals import Signal

    async with sessions() as s:
        return await s.scalar(select(Signal).where(Signal.candle_time == candle_time))


BREAKOUT = datetime(2024, 1, 31, 7, 30, tzinfo=UTC)  # the M15 bar of london_day's signal


async def test_catch_up_evaluates_the_candles_missed_and_marks_old_ones_late(
    sessions, redis
) -> None:  # type: ignore[no-untyped-def]
    from app.signals.worker import LAST_EVALUATED_KEY

    await _london_breakout_ready(sessions)
    await redis.set(
        LAST_EVALUATED_KEY.format(tf="M15"),
        json.dumps({"candle": (BREAKOUT - timedelta(minutes=30)).isoformat()}),
    )
    worker = EngineWorker(sessions, redis)
    now = BREAKOUT + timedelta(hours=1, minutes=30)  # down for an hour and a half
    handled = await worker.catch_up(now)
    assert handled == 7  # 07:15 … 08:45, each closed before `now`
    signal = await _signal_at(sessions, BREAKOUT)
    assert signal is not None  # analysed and on record…
    assert signal.status == "rejected" and signal.reject_reason == "LATE_CANDLE"  # …never traded
    # The same close then arriving on the live channel is not evaluated a second time.
    assert await worker.handle({"timeframe": "M15", "time": BREAKOUT.isoformat()}) is None
    cursor = json.loads(await redis.get(LAST_EVALUATED_KEY.format(tf="M15")))
    assert cursor["candle"] == (now - timedelta(minutes=15)).isoformat()  # 08:45: caught up


async def test_a_candle_missed_by_seconds_is_still_tradable(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    from app.signals.worker import LAST_EVALUATED_KEY

    await _london_breakout_ready(sessions)
    await redis.set(
        LAST_EVALUATED_KEY.format(tf="M15"),
        json.dumps({"candle": (BREAKOUT - timedelta(minutes=15)).isoformat()}),
    )
    now = BREAKOUT + timedelta(minutes=15, seconds=30)  # closed 30 s ago: a quick restart
    assert await EngineWorker(sessions, redis).catch_up(now) == 1
    signal = await _signal_at(sessions, BREAKOUT)
    assert signal is not None and signal.reject_reason != "LATE_CANDLE"


async def test_no_cursor_means_no_catch_up(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await _london_breakout_ready(sessions)
    assert await EngineWorker(sessions, redis).catch_up(BREAKOUT + timedelta(hours=2)) == 0
    assert await _signal_at(sessions, BREAKOUT) is None  # history is not replayed as signals


def _bar(t: datetime):  # type: ignore[no-untyped-def]
    from app.data.live import _Bar

    return _Bar(t, 1.0, 1.0, 1.0, 1.0)
