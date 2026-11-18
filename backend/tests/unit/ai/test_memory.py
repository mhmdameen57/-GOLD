"""Setup memory: keys, similar-setup stats, live sync, early-close follow-up, backtest seed."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import pytest
from sqlalchemy import select

from app.ai.memory import (
    LEVELS,
    PATHS_KEY,
    follow_early_closes,
    path_bucket,
    room_bucket,
    seed_rows,
    setup_key,
    similar_paths,
    similar_setups,
    sync_memory,
)
from app.ai.trader import _memory
from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig
from app.backtest.runner import execute
from app.data.repository import upsert_candles
from app.data.resample import resample
from app.data.types import Candle
from app.models.ai import AiReview, SetupOutcome
from app.models.execution import Execution
from app.models.signals import Signal, SystemState
from app.strategies import AIScalper
from app.strategies.base import Reason, Vote
from tests.unit.analysis.helpers import random_walk

NOW = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
KEY = {
    "setup": "resistance_touch",
    "h1_trend": "sideways",
    "session": "new_york",
    "direction": "SELL",
    "room_bucket": "<0.5",
}


def test_keys_and_buckets() -> None:
    assert [room_bucket(x) for x in (0.2, 0.6, 0.9, 1.2, 2.0, None)] == [
        "<0.5",
        "0.5-0.8",
        "0.8-1",
        "1-1.5",
        ">=1.5",
        "none",
    ]
    assert room_bucket(1.0, known=False) == "unknown"
    at = datetime(2026, 10, 6, 14, 0, tzinfo=UTC)  # 14:00 UTC: New York
    assert setup_key("SELL", ["resistance_touch", "trend_sideways", "ai_pending"], at, 0.3) == KEY
    assert setup_key("BUY", ["ltf_sweep"], at, None)["h1_trend"] == "sideways"  # type: ignore[index]
    assert setup_key("BUY", ["breakout"], at, 1.0) is None  # not a setup this memory knows
    assert path_bucket(20, -0.4) == "15-30|-0.6..-0.3"
    assert path_bucket(500, 2.0) == "120+|>0.6"


async def _rows(sessions, source: str, n: int, r: float, **over: Any) -> None:  # type: ignore[no-untyped-def]
    when = over.pop("time", None)
    async with sessions() as s:
        for i in range(n):
            s.add(
                SetupOutcome(
                    strategy="ai_scalper",
                    source=source,
                    ref=f"{source}-{r}-{i}-{over}-{when}",
                    time=when or NOW - timedelta(days=400 + i),
                    room=0.3,
                    result_r=r,
                    exit="sl" if r < 0 else "tp2",
                    **{**KEY, **over},
                )
            )
        await s.commit()


async def test_similar_setups_uses_the_narrowest_key_with_enough_history(sessions) -> None:  # type: ignore[no-untyped-def]
    # 10 exact matches: too few → the next level (no session) with 40 rows is used.
    await _rows(sessions, "backtest", 10, 1.0)
    await _rows(sessions, "backtest", 30, -1.0, session="london")
    async with sessions() as s:
        out = await similar_setups(s, "ai_scalper", KEY, NOW)
    assert out is not None and out["matched_on"] == list(LEVELS[1])
    assert out["history_5y"] == {"n": 40, "win_rate": 0.25, "avg_r": -0.5, "profit_factor": 0.33}
    # Live proposals count only in the last 30 days, live trades whenever they happened.
    await _rows(sessions, "review", 2, 1.5, time=NOW - timedelta(days=3))
    await _rows(sessions, "review", 2, -1.0, time=NOW - timedelta(days=60))
    await _rows(sessions, "trade", 1, 0.5, time=NOW - timedelta(days=90))
    async with sessions() as s:
        out = await similar_setups(s, "ai_scalper", KEY, NOW)
        assert out["live_last_30d"]["n"] == 2 and out["live_last_30d"]["avg_r"] == 1.5  # type: ignore[index]
        assert out["live_trades"]["n"] == 1  # type: ignore[index]
        # Nothing comparable at all → None; an unknown room never matches a room level.
        assert await similar_setups(s, "ai_scalper", {**KEY, "setup": "ltf_sweep"}, NOW) is None


async def test_the_entry_review_sees_the_memory(sessions) -> None:  # type: ignore[no-untyped-def]
    await _rows(sessions, "backtest", 35, -0.2)
    vote = Vote(
        direction="SELL",
        entry=2000.0,
        stop_loss=2004.0,
        take_profits=(1996.0, 1990.0),
        confidence=0.5,
        reasons=(Reason("resistance_touch", {}), Reason("trend_sideways", {})),
    )
    at = datetime(2026, 10, 6, 14, 0, tzinfo=UTC)
    async with sessions() as s:
        out = await _memory(s, "ai_scalper", vote, at, {"room_to_opposing_zone_atr": 0.3})
    assert out is not None and out["history_5y"]["n"] == 35


async def test_sync_adds_resolved_reviews_and_closed_trades_once(sessions) -> None:  # type: ignore[no-untyped-def]
    bar = datetime(2026, 10, 6, 13, 55, tzinfo=UTC)
    setup = {
        "entry": 2000.0,
        "stop_loss": 2004.0,
        "take_profits": [1996.0, 1990.0],
        "reasons": ["resistance_touch", "trend_sideways"],
        "facts": {"room_to_opposing_zone_atr": 0.3},
    }
    async with sessions() as s:
        for decision, outcome, r in (
            ("enter", "tp2", 1.75),
            ("skip", "sl", -1.0),
            ("skip", "pending", None),
        ):
            s.add(
                AiReview(
                    symbol="XAUUSD",
                    strategy="ai_scalper",
                    timeframe="M5",
                    candle_time=bar,
                    direction="SELL",
                    setup=setup,
                    decision=decision,
                    outcome=outcome,
                    result_r=r,
                )
            )
        sig = Signal(
            timeframe="M5",
            candle_time=bar,
            direction="SELL",
            entry=Decimal("2000"),
            stop_loss=Decimal("2004"),
            take_profits={"values": [1996.0, 1990.0]},
            risk_reward=Decimal("1.75"),
            confidence=Decimal("0.7"),
            strategy="ai_scalper",
            votes={"items": []},
            reasons={"items": [{"code": "resistance_touch"}, {"code": "trend_sideways"}]},
            status="closed",
            valid_until=bar,
        )
        s.add(sig)
        await s.flush()
        s.add(
            Execution(
                signal_id=sig.id,
                actor="auto",
                broker="fake",
                symbol="XAUUSD",
                side="SELL",
                status="closed",
                lots=Decimal("0.1"),
                stop_loss=Decimal("2004"),
                risk_amount=Decimal("40"),
                pnl=Decimal("70"),
                close_reason="broker",
            )
        )
        await s.commit()
    async with sessions() as s:
        assert await sync_memory(s) == 3  # two resolved reviews + one trade
        assert await sync_memory(s) == 0  # once only
        rows = (await s.scalars(select(SetupOutcome).order_by(SetupOutcome.id))).all()
    assert [(r.source, r.decision, r.result_r) for r in rows] == [
        ("review", "enter", 1.75),
        ("review", "skip", -1.0),
        ("trade", "enter", 1.75),  # 70 / 40 realized
    ]
    assert all(r.room_bucket == "<0.5" and r.session == "new_york" for r in rows)


async def test_an_early_close_is_followed_as_if_held(sessions) -> None:  # type: ignore[no-untyped-def]
    closed = datetime(2026, 10, 6, 14, 0, tzinfo=UTC)
    async with sessions() as s:
        sig = Signal(
            timeframe="M5",
            candle_time=closed - timedelta(minutes=30),
            direction="BUY",
            entry=Decimal("2000"),
            stop_loss=Decimal("1996"),
            take_profits={"values": [2004.0, 2010.0]},
            risk_reward=Decimal("1.75"),
            confidence=Decimal("0.7"),
            strategy="ai_scalper",
            votes={"items": []},
            reasons={"items": []},
            status="closed",
            valid_until=closed,
        )
        s.add(sig)
        await s.flush()
        s.add(
            Execution(
                signal_id=sig.id,
                actor="auto",
                broker="fake",
                symbol="XAUUSD",
                side="BUY",
                status="closed",
                lots=Decimal("0.1"),
                fill_price=Decimal("2000"),
                stop_loss=Decimal("1996"),
                tp1=Decimal("2004"),
                take_profit=Decimal("2010"),
                risk_amount=Decimal("40"),
                pnl=Decimal("-10"),  # closed at -0.25 R
                close_reason="ai_exit",
                closed_at=closed,
            )
        )
        # Held, it would have reached TP1 then TP2: +0.5 + 1.25 = +1.75 R.
        path = [(1999.0, 2004.5, 1998.5, 2004.2), (2004.2, 2010.5, 2004.0, 2010.2)]
        await upsert_candles(
            s,
            "XAUUSD",
            "M1",
            [
                Candle(closed + timedelta(minutes=i), o, h, lo, c)
                for i, (o, h, lo, c) in enumerate(path)
            ],
        )
        await s.commit()
    async with sessions() as s:
        assert await follow_early_closes(s, "XAUUSD", closed + timedelta(minutes=5)) == 1
        e = await s.scalar(select(Execution))
    held = e.details["if_held"]
    assert held["outcome"] == "tp2" and held["r"] == pytest.approx(1.75)
    assert held["actual_r"] == -0.25 and held["saved_r"] == pytest.approx(-2.0)


def test_seed_rows_measure_the_room_without_look_ahead() -> None:
    m5 = random_walk(288 * 30, seed=21, freq="5min")
    frames = {"M5": m5, "H1": resample(m5, "H1"), "H4": resample(m5, "H4")}
    start, end = m5.index[0].to_pydatetime(), m5.index[-1].to_pydatetime()
    params = {"max_cost_r": 5.0, "killzones": False}
    config = EngineConfig(risk_percent=0.5, **AIScalper.engine_overrides)
    result = execute("ai_scalper", params, frames, start, end, CostModel(), config)
    trades = [t for t in result.trades if t.exits]  # type: ignore[union-attr]
    rows, paths = seed_rows("ai_scalper", trades, frames)
    assert rows and len(rows) == len(trades)
    assert {r["setup"] for r in rows} <= {"support_touch", "resistance_touch", "ltf_sweep"}
    assert all(r["source"] == "backtest" and r["time"] > start for r in rows)
    assert paths and all(n >= reached for n, reached, _ in paths.values())
    # The room seen for a setup does not change when later bars are cut off.
    first = rows[len(rows) // 2]
    cut = {tf: f[f.index <= first["time"]] for tf, f in frames.items()}
    t = next(x for x in trades if pd.Timestamp(x.signal_time).isoformat() == first["ref"])
    again, _ = seed_rows("ai_scalper", [t], cut)
    assert again[0]["room"] == first["room"]


async def test_similar_paths_from_the_seed(sessions) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        s.add(
            SystemState(
                key=PATHS_KEY.format(strategy="ai_scalper"),
                value={
                    "buckets": {"15-30|-0.6..-0.3": [40, 10, -16.0], "0-15|0..0.3": [5, 4, 3.0]}
                },
            )
        )
        await s.commit()
        out = await similar_paths(s, "ai_scalper", 20, -0.4)
        assert out == {
            "bucket": "15-30|-0.6..-0.3",
            "n": 40,
            "reached_target_1": 0.25,
            "avg_final_r": -0.4,
        }
        assert await similar_paths(s, "ai_scalper", 5, 0.1) is None  # 5 samples: too few
        assert await similar_paths(s, "sweep_bos", 20, -0.4) is None  # never seeded
