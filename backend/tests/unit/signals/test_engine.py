"""Signal engine: parity with the backtest, filters, risk, idempotency, events."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest
from sqlalchemy import select

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.core.events import DATA_STALE_KEY
from app.data.repository import upsert_candles
from app.data.resample import frame_to_candles, resample
from app.models.audit import AuditLog
from app.models.market import EconomicEvent
from app.models.signals import EngineSettings, Signal, StrategyConfig
from app.risk.kill_switch import set_state
from app.signals.engine import SignalEngine
from app.strategies import LondonBreakout, TrendPullback
from tests.unit.analysis.helpers import random_walk
from tests.unit.backtest.test_strategies_walkforward import london_day
from tests.unit.signals.conftest import configure

FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)
BREAK_BAR = datetime(2024, 1, 31, 7, 30, tzinfo=UTC)


async def store(sessions, frames) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        for tf, df in frames.items():
            await upsert_candles(s, "XAUUSD", tf, frame_to_candles(df))
        await s.commit()


async def setup_london(sessions, up: bool = True) -> None:  # type: ignore[no-untyped-def]
    await configure(sessions, london_breakout=True, trend_pullback=False)
    async with sessions() as s:  # defaults of the strategy (window 07:00) for this scenario
        cfg = await s.get(StrategyConfig, "london_breakout")
        cfg.params = {}  # type: ignore[union-attr]
        await s.commit()
    await store(sessions, london_day(break_up=up))


async def test_approved_signal_is_stored_audited_and_published(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    result = await SignalEngine(sessions, redis).on_candle_closed("M15", BREAK_BAR)
    sig = result.signal
    assert sig is not None and result.evaluated == ["london_breakout"]
    assert sig["status"] == "active" and sig["reject_reason"] is None
    assert sig["direction"] == "BUY" and sig["stop_loss"] == 2000.0
    assert sig["entry"] == 2004.0 and sig["take_profits"] == [2010.0, 2016.0]  # 1.5R and 3R
    # Sizing on the paper account: $10,000 × 0.5% = $50 at $4 risk × 100 oz → 0.12 lots.
    assert sig["lots"] == 0.12 and sig["risk_amount"] == pytest.approx(48.0)
    # Actionable for ttl_bars (4) entry bars after the close of the break bar.
    assert sig["valid_until"] == (BREAK_BAR + timedelta(minutes=15 * 5)).isoformat()
    assert sig["reasons"][0] == {"code": "asian_range_break", "params": {"side": "high"}}

    published = await events()
    assert [e["type"] for e in published] == ["signal.created"]
    assert published[0]["channel"] == "signals" and published[0]["data"]["id"] == sig["id"]
    async with sessions() as s:
        log = (await s.scalars(select(AuditLog).where(AuditLog.entity_id == sig["id"]))).one()
        assert (
            log.action == "signal.created"
            and log.payload["votes"][0]["strategy"] == "london_breakout"
        )


async def test_no_signal_on_other_bars_or_timeframes(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    engine = SignalEngine(sessions, redis)
    assert (await engine.on_candle_closed("M15", BREAK_BAR - timedelta(minutes=15))).signal is None
    assert (await engine.on_candle_closed("H1", BREAK_BAR)).evaluated == []


async def test_reprocessing_the_same_bar_is_idempotent(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    engine = SignalEngine(sessions, redis)
    first = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    again = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    assert first and again and first["id"] == again["id"]
    async with sessions() as s:
        assert len((await s.scalars(select(Signal))).all()) == 1


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        ("kill", "KILL_SWITCH"),
        ("stale", "DATA_STALE"),
        ("news", "FILTER_NEWS"),
        ("spread", "FILTER_SPREAD"),
        ("min_rr", "RISK_MIN_RR"),
        ("max_open", "RISK_MAX_OPEN"),
        ("tiny_account", "RISK_BELOW_MIN_LOT"),
    ],
)
async def test_rejections_are_stored_with_reason(sessions, redis, prepare, reason) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    async with sessions() as s:
        settings = await s.get(EngineSettings, 1)
        if prepare == "kill":
            await set_state(redis, s, active=True, actor="user:test")
        elif prepare == "stale":
            await redis.set(DATA_STALE_KEY, "1")
        elif prepare == "news":
            s.add(
                EconomicEvent(
                    source="t",
                    external_id="nfp",
                    time=BREAK_BAR + timedelta(minutes=30),
                    country="USD",
                    title="Non-Farm Employment Change",
                    impact="high",
                )
            )
        elif prepare == "spread":
            await redis.set("market:spread:XAUUSD", "1.5")  # 5 × typical 0.30
        elif prepare == "min_rr":
            settings.min_risk_reward = Decimal("2.0")  # type: ignore[union-attr]
        elif prepare == "max_open":
            settings.max_open_trades = 0  # type: ignore[union-attr]
        elif prepare == "tiny_account":
            settings.account_balance = Decimal("100")  # type: ignore[union-attr]
        await s.commit()

    sig = (await SignalEngine(sessions, redis).on_candle_closed("M15", BREAK_BAR)).signal
    assert sig is not None and sig["status"] == "rejected" and sig["reject_reason"] == reason
    assert sig["outcome"] == "none" and sig["lots"] is None
    async with sessions() as s:
        log = (await s.scalars(select(AuditLog).where(AuditLog.action == "signal.rejected"))).one()
        assert log.reason == reason


async def test_disabled_strategy_does_not_run(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    await configure(sessions, london_breakout=False)
    result = await SignalEngine(sessions, redis).on_candle_closed("M15", BREAK_BAR)
    assert result.signal is None and result.evaluated == []


async def test_live_engine_matches_backtest_decisions(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """FR-BT-07: on the same candles, the live engine takes exactly the backtest's decisions."""
    h1 = random_walk(4000, seed=3)
    h1.index = pd.date_range("2024-01-01", periods=len(h1), freq="1h", tz="UTC", name="time")
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    await store(sessions, frames)
    await configure(sessions, london_breakout=False, trend_pullback=True)
    async with sessions() as s:  # neutral risk settings so nothing is rejected
        st = await s.get(EngineSettings, 1)
        st.min_risk_reward, st.max_open_trades = Decimal("0"), 1000  # type: ignore[union-attr]
        await s.commit()

    strat = TrendPullback()
    bt = run_backtest(strat, strat.prepare(frames), FREE, EngineConfig())
    live_window_start = h1.index[1600]  # engine loads 1500 bars: compare where it has full history
    expected = [t for t in bt.trades if t.signal_time >= live_window_start][:6]
    assert len(expected) >= 3, "scenario should produce several trades"

    engine = SignalEngine(sessions, redis)
    for t in expected:
        sig = (await engine.on_candle_closed("H1", t.signal_time.to_pydatetime())).signal
        assert sig is not None, f"backtest traded at {t.signal_time}, engine did not"
        assert sig["direction"] == t.direction
        assert sig["stop_loss"] == pytest.approx(t.stop_loss, abs=1e-3)
        assert sig["take_profits"] == pytest.approx(list(t.take_profits), abs=1e-3)


async def test_london_default_live_params_come_from_the_p2_report(sessions) -> None:  # type: ignore[no-untyped-def]
    await configure(sessions)
    async with sessions() as s:
        lb = await s.get(StrategyConfig, "london_breakout")
        tp = await s.get(StrategyConfig, "trend_pullback")
        st = await s.get(EngineSettings, 1)
    assert lb.enabled and lb.params == {"window_start": 8, "rr1": 1.5, "max_range_atr": 1.5}  # type: ignore[union-attr]
    assert not lb.execution_enabled  # type: ignore[union-attr]
    assert not tp.enabled and tp.disabled_reason == "NO_EDGE_P2"  # type: ignore[union-attr]
    assert st.risk_percent == Decimal("0.50")  # type: ignore[union-attr]
    assert LondonBreakout(lb.params).params.window_start == 8  # type: ignore[union-attr]
