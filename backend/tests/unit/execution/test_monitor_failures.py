"""Broker refusals during position management, and sizing on the broker's own contract.

Regression tests for the 2026-11-18 review (docs/reports/system-review-and-agentic.md, E1–E4):
  * one refused modification aborted the whole monitor pass and rolled back what the broker had
    already done, so the TP1 half was closed again on every pass
  * the kill switch was marked done even when some closes failed
  * a P/L read while the closing deal lagged was stored as final (MT5 adapter)
  * lots were sized on 100 oz whatever the broker's contract
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from sqlalchemy import select

from app.execution.fake import FakeBroker
from app.execution.monitor import BE_PENDING, KILL_DONE_KEY, Monitor
from app.execution.mt5 import MT5Broker
from app.execution.service import ExecutionService
from app.models.audit import AuditLog
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import set_state
from app.risk.sizing import SymbolSpec
from app.signals.config import load_settings

_minutes = iter(range(1, 10_000))


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker(bid=2000.0, spread=0.3)


@pytest.fixture
async def service(sessions, redis, broker) -> ExecutionService:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await load_settings(s)).execution_mode = "semi_auto"
        await s.commit()
    return ExecutionService(sessions, redis, broker)


async def add_signal(sessions) -> str:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    async with sessions() as s:
        sig = Signal(
            timeframe="M15",
            candle_time=now - timedelta(minutes=15 * next(_minutes)),
            direction="BUY",
            entry=Decimal("2000.3"),
            stop_loss=Decimal("1995.0"),
            take_profits={"values": [2010.0, 2020.0]},
            risk_reward=Decimal("1.8"),
            confidence=Decimal("0.7"),
            strategy="london_breakout",
            votes={"items": []},
            reasons={"items": []},
            status="active",
            valid_until=now + timedelta(hours=1),
        )
        s.add(sig)
        await s.commit()
        return str(sig.id)


async def row(sessions, signal_id) -> Execution:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        e = await s.scalar(select(Execution).where(Execution.signal_id == signal_id))
        assert e is not None
        return e


# --- E1: a refusal stays with its position ------------------------------------------------------


async def test_refused_break_even_keeps_the_tp1_half(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await add_signal(sessions), "user:test")
    monitor = Monitor(service)
    broker.set_price(2010.5)
    broker.fail_modify = ["INVALID_STOPS"]  # the break-even stop is refused (freeze level)

    counts = await monitor.run_once()  # used to raise and roll the pass back

    assert counts["partial"] == 1
    e = await row(sessions, e.signal_id)
    assert e.stage == 1 and e.status == "partial" and e.remaining_lots == Decimal("0.05")
    assert e.details[BE_PENDING] is True and e.stop_loss == Decimal("1995.0")
    assert broker.open[e.ticket].lots == Decimal("0.05")

    counts = await monitor.run_once()  # the next pass retries the stop, not the half
    assert counts["partial"] == 0
    assert broker.open[e.ticket].lots == Decimal("0.05")
    e = await row(sessions, e.signal_id)
    assert e.stop_loss == e.fill_price == broker.open[e.ticket].sl
    assert BE_PENDING not in e.details
    async with sessions() as s:
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert actions.count("execution.broker_refused") == 1
    assert "execution.break_even" in actions


async def test_one_refused_position_does_not_stop_the_others(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    a = await service.execute(await add_signal(sessions), "user:test")
    b = await service.execute(await add_signal(sessions), "user:test")
    monitor = Monitor(service)
    broker.set_price(2010.5)  # both at TP1
    broker.fail_close = ["PRICE_CHANGED"]  # the first partial close is a requote

    counts = await monitor.run_once()

    rows = [await row(sessions, x.signal_id) for x in (a, b)]
    assert sorted(r.stage for r in rows) == [0, 1]  # the refused one waits, the other is done
    assert counts["partial"] == 1
    assert (await monitor.run_once())["partial"] == 1  # the refused one, on the next pass
    assert all(r.stage == 1 for r in [await row(sessions, x.signal_id) for x in (a, b)])


async def test_lost_link_keeps_what_the_broker_did(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await add_signal(sessions), "user:test")
    monitor = Monitor(service)
    broker.set_price(2010.5)
    broker.fail_modify = ["BROKER_DISCONNECTED"]  # the half closed, then the link dropped

    with pytest.raises(Exception, match="BROKER_DISCONNECTED"):
        await monitor.run_once()

    e = await row(sessions, e.signal_id)
    assert e.stage == 1 and e.remaining_lots == Decimal("0.05") and e.details[BE_PENDING]


# --- E2: the kill switch is done only when every position is closed -----------------------------


async def test_kill_switch_retries_a_position_it_could_not_close(  # type: ignore[no-untyped-def]
    service, sessions, redis, broker
) -> None:
    await service.execute(await add_signal(sessions), "user:test")
    await service.execute(await add_signal(sessions), "user:test")
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test", close_positions=True)
    monitor = Monitor(service)
    broker.fail_close = ["MARKET_CLOSED"]

    assert (await monitor.run_once())["killed"] == 1
    assert len(broker.open) == 1 and await redis.get(KILL_DONE_KEY) is None

    assert (await monitor.run_once())["killed"] == 1  # the one left, on the next pass
    assert broker.open == {} and await redis.get(KILL_DONE_KEY) is not None
    assert (await monitor.run_once())["killed"] == 0


# --- E4: lots sized on the broker's contract ----------------------------------------------------


async def test_lots_follow_the_brokers_contract_size(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    standard = await service.execute(await add_signal(sessions), "user:test")
    broker.spec = SymbolSpec(contract_size=Decimal("10"))  # a 10 oz gold contract
    small = await service.execute(await add_signal(sessions), "user:test")

    # Same money at risk, ten times the lots (each rounded down to the 0.01 step).
    assert standard.lots == Decimal("0.09")
    assert small.lots == Decimal("0.94")
    assert small.risk_amount == small.lots * Decimal("5.3") * 10
    assert abs(small.risk_amount - standard.risk_amount) < Decimal("5")
    assert (await row(sessions, small.signal_id)).details["value_per_lot"] == 10.0


# --- E3, E4: the MT5 adapter --------------------------------------------------------------------


def _deal(entry: int, volume: float, profit: float, commission: float = 0.0) -> Any:
    return SimpleNamespace(
        entry=entry, volume=volume, profit=profit, commission=commission, swap=0.0, fee=0.0
    )


def _mt5(deals: list[Any], *, calc: float | None = 100.0) -> Any:
    return SimpleNamespace(
        DEAL_ENTRY_IN=0,
        DEAL_ENTRY_OUT=1,
        DEAL_ENTRY_OUT_BY=3,
        ORDER_TYPE_BUY=0,
        history_deals_get=lambda **_: deals,
        symbol_info=lambda _s: SimpleNamespace(volume_step=0.01, volume_min=0.01, volume_max=200.0),
        symbol_info_tick=lambda _s: SimpleNamespace(bid=2000.0, ask=2000.3, time=0),
        order_calc_profit=lambda *_: calc,
        last_error=lambda: (1, "x"),
    )


def _broker(mt5: Any) -> MT5Broker:
    return MT5Broker(1, "x", "Demo", mt5_module=mt5)


async def test_pnl_is_unknown_until_the_closing_deal_is_in_the_history() -> None:
    entry = _deal(0, 0.10, 0.0, -0.7)
    half = _deal(1, 0.05, 50.0, -0.35)

    assert await _broker(_mt5([entry])).realized_pnl("1") is None  # stopped out, deal lagging
    assert await _broker(_mt5([entry, half])).realized_pnl("1") is None  # only the TP1 half
    assert await _broker(_mt5([entry])).position_traded("1") is True
    assert await _broker(_mt5([])).position_traded("1") is False

    rest = _deal(1, 0.05, 0.0, -0.35)
    assert await _broker(_mt5([entry, half, rest])).realized_pnl("1") == Decimal("48.60")


async def test_symbol_spec_prices_the_contract_in_the_account_currency() -> None:
    spec = await _broker(_mt5([], calc=10.0)).symbol_spec("XAUUSD.m")  # 10 oz, USD
    assert spec.contract_size == Decimal("10") and spec.lot_step == Decimal("0.01")
    assert spec.max_lot == Decimal("50")  # the platform's own cap stays below the broker's

    with pytest.raises(Exception, match="cannot price"):
        await _broker(_mt5([], calc=None)).symbol_spec("XAUUSD")
