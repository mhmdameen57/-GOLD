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
