"""C3: the signal engine never issues a trade against another open idea on the symbol.

The London breakout fires a BUY on the M15 bar of BREAK_BAR (closing 07:45); the other side is
put in the database by hand: an open execution, a signal of another timeframe, or a position
opened by hand that the execution worker reported."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.execution.service import LOCK_KEY
from app.models.audit import AuditLog
from app.models.execution import Execution
from app.models.signals import EngineSettings, Signal
from app.signals import engine as engine_module
from app.signals.engine import SignalEngine
from tests.unit.signals.test_engine import BREAK_BAR, setup_london

CLOSE = BREAK_BAR + timedelta(minutes=15)  # the M15 break bar closes at 07:45


async def other(sessions, direction="SELL", *, timeframe="M5", close=CLOSE, status="active",
                risk="40", **kw) -> str:  # type: ignore[no-untyped-def]  # fmt: skip
    """A signal of another strategy whose bar closed at `close`."""
    async with sessions() as s:
        sig = Signal(
            timeframe=timeframe,
            candle_time=close - {"M5": timedelta(minutes=5), "H1": timedelta(hours=1)}[timeframe],
            direction=direction,
            entry=Decimal("2004"),
            stop_loss=Decimal("2008") if direction == "SELL" else Decimal("2000"),
            take_profits={"values": [2000.0, 1996.0]},
            risk_reward=Decimal("1.5"),
            confidence=Decimal("0.7"),
            strategy="ai_scalper",
            votes={"items": []},
            reasons={"items": []},
            status=status,
            valid_until=datetime.now(UTC) + timedelta(days=1),
            risk_amount=Decimal(risk),
            lots=Decimal("0.10"),
            **kw,
        )
        s.add(sig)
        await s.commit()
        return str(sig.id)


async def set_mode(sessions, mode: str) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await s.get(EngineSettings, 1)).execution_mode = mode  # type: ignore[union-attr]
        await s.commit()


async def status_of(sessions, sid: str) -> Signal:  # type: ignore[no-untyped-def]
    import uuid

    async with sessions() as s:
        return await s.get(Signal, uuid.UUID(sid))  # type: ignore[return-value]


async def run(sessions, redis):  # type: ignore[no-untyped-def]
    return (await SignalEngine(sessions, redis).on_candle_closed("M15", BREAK_BAR)).signal


async def test_alone_the_breakout_is_issued(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    sig = await run(sessions, redis)
    assert sig["status"] == "active" and sig["direction"] == "BUY"


async def test_against_an_open_execution(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    await set_mode(sessions, "auto")
    sid = await other(sessions, close=CLOSE - timedelta(hours=1), status="open")
    async with sessions() as s:
        import uuid

        s.add(
            Execution(
                signal_id=uuid.UUID(sid),
                actor="auto",
                broker="fake",
                symbol="XAUUSD",
                side="SELL",
                status="open",
                lots=Decimal("0.10"),
                stop_loss=Decimal("2008"),
                risk_amount=Decimal("40"),
            )
        )
        await s.commit()
    sig = await run(sessions, redis)
    assert sig["status"] == "rejected" and sig["reject_reason"] == "CONFLICT_OPPOSITE"
    assert sig["lots"] is None and sig["risk_amount"] is None
    async with sessions() as s:
        log = (await s.scalars(select(AuditLog).where(AuditLog.action == "signal.rejected"))).one()
    assert log.reason == "CONFLICT_OPPOSITE"
    assert log.payload["detail"]["against"][0]["kind"] == "position"
    assert "against the open position SELL" in log.payload["detail"]["message"]


async def test_same_instant_opposite_signals_both_drop(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    """M5 SELL and M15 BUY from the 07:45 close: they disagree, neither trades."""
    await setup_london(sessions)
    first = await other(sessions)
    sig = await run(sessions, redis)
    assert sig["status"] == "rejected" and sig["reject_reason"] == "CONFLICT_SIMULTANEOUS"
    earlier = await status_of(sessions, first)
    assert earlier.status == "cancelled" and earlier.reject_reason == "CONFLICT_SIMULTANEOUS"
    assert earlier.outcome == "none"
    published = [e for e in await events() if e["type"] == "signal.updated"]
    assert published and published[0]["data"]["id"] == first
    async with sessions() as s:
        log = (await s.scalars(select(AuditLog).where(AuditLog.action == "signal.cancelled"))).one()
    assert log.entity_id == first


async def test_an_earlier_signal_keeps_the_market(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    first = await other(sessions, close=CLOSE - timedelta(minutes=5))
    sig = await run(sessions, redis)
    assert sig["reject_reason"] == "CONFLICT_OPPOSITE"
    assert (await status_of(sessions, first)).status == "active"


async def test_no_cancel_while_an_order_is_being_sent(sessions, redis, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The execution lease is held: the other signal may be the order in flight, so it stays."""
    monkeypatch.setattr(engine_module, "CANCEL_WAIT", 0.2)
    await setup_london(sessions)
    first = await other(sessions)
    await redis.set(LOCK_KEY, "someone-else")
    sig = await run(sessions, redis)
    assert sig["reject_reason"] == "CONFLICT_OPPOSITE"
    assert (await status_of(sessions, first)).status == "active"


async def test_against_a_position_opened_by_hand(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    hand = {"ticket": "555", "symbol": "XAUUSD.e", "direction": "SELL", "lot": 0.1,
            "open_price": 2004.0, "stop_loss": None}  # fmt: skip
    other_symbol = {**hand, "ticket": "556", "symbol": "EURUSD"}
    await redis.set("execution:status", json.dumps({"external": [other_symbol]}))
    assert (await run(sessions, redis))["status"] == "active"  # another instrument: no conflict


@pytest.mark.parametrize("symbol", ["XAUUSD.e", "GOLD"])
async def test_hand_opened_gold_blocks_the_other_side(sessions, redis, symbol) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    hand = {"ticket": "555", "symbol": symbol, "direction": "SELL", "lot": 0.1,
            "open_price": 2004.0, "stop_loss": 2010.0}  # fmt: skip
    await redis.set("execution:status", json.dumps({"external": [hand]}))
    sig = await run(sessions, redis)
    assert sig["reject_reason"] == "CONFLICT_OPPOSITE"


async def test_risk_on_one_side_is_capped(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """$10,000 × 1 % = $100 per side: $60 open + the breakout's $48 is over it."""
    await setup_london(sessions)
    await other(sessions, "BUY", close=CLOSE - timedelta(minutes=5), risk="60")
    sig = await run(sessions, redis)
    assert sig["reject_reason"] == "EXPOSURE_DIRECTION_CAP"


async def test_same_side_within_the_cap_is_issued(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    await other(sessions, "BUY", close=CLOSE - timedelta(minutes=5), risk="50")
    assert (await run(sessions, redis))["status"] == "active"


async def test_an_expired_unsent_signal_is_no_position_when_trading(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """Signals-only: the paper trade counts (it is the account). Trading: it never opened."""
    await setup_london(sessions)
    await other(sessions, timeframe="H1", close=CLOSE - timedelta(hours=1), status="expired")
    await set_mode(sessions, "semi_auto")
    assert (await run(sessions, redis))["status"] == "active"


async def test_an_expired_paper_trade_counts_in_signals_only(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    await other(sessions, timeframe="H1", close=CLOSE - timedelta(hours=1), status="expired")
    assert (await run(sessions, redis))["reject_reason"] == "CONFLICT_OPPOSITE"
