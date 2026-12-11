"""M1-T04..T10, M1-T16: the money-safety fixes of the 2026-12-06 review (E5, E7, E8, E9, E12,
E13, R7) against the in-memory broker and a fake MetaTrader5 module."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from pydantic import ValidationError
from sqlalchemy import update

from app.execution.base import OrderResult
from app.execution.fake import FakeBroker
from app.execution.monitor import Monitor
from app.execution.mt5 import MT5Broker, server_epoch
from app.execution.service import ExecutionService
from app.execution.worker import ExecutionWorker
from app.models.execution import Execution
from app.risk.kill_switch import set_state
from app.risk.sizing import risk_amount
from app.signals.config import load_settings
from tests.unit.execution.test_execution import (
    _uuid,
    add_signal,
    get,
    refused,
    service_config,
    set_mode,
)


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
    await set_mode(sessions, "semi_auto")
    return ExecutionService(sessions, redis, broker, service_config())


# --- E5 (M1-T04): netting accounts ------------------------------------------------------------


async def test_a_netting_account_is_refused(service, broker, sessions) -> None:  # type: ignore[no-untyped-def]
    broker.hedging = False
    assert await refused(service, await add_signal(sessions)) == "ACCOUNT_NETTING"
    assert broker.orders == []


# --- E7 (M1-T05): another account's trades ----------------------------------------------------


async def test_the_monitor_leaves_another_accounts_trades_alone(service, broker, sessions) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    # The owner switched the terminal to another account: that position is not on this one.
    async with sessions() as s:
        await s.execute(update(Execution).where(Execution.id == e.id).values(account="2002@Other"))
        await s.commit()
    broker.open.clear()

    monitor = Monitor(service)
    monitor.account = "1001@Fake-Demo"
    await monitor.run_once()
    assert (await get(sessions, Execution, _uuid(sid))).status == "open"  # untouched

    monitor.account = None  # what the monitor did before: "the position is gone, so closed"
    await monitor.run_once()
    assert (await get(sessions, Execution, _uuid(sid))).status == "closed"


# --- E8 (M1-T06): two executions at once ------------------------------------------------------


async def test_two_executions_at_once_respect_the_open_trade_limit(
    service, broker, sessions
) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await load_settings(s)).max_open_trades = 1
        await s.commit()
    a, b = await add_signal(sessions), await add_signal(sessions)
    quote = broker.quote

    async def slow_quote(symbol: str) -> Any:
        await asyncio.sleep(0.02)  # both requests are past their limit check before either inserts
        return await quote(symbol)

    broker.quote = slow_quote  # type: ignore[method-assign]
    results = await asyncio.gather(
        service.execute(a, "user:test"), service.execute(b, "auto:x"), return_exceptions=True
    )
    opened = [r for r in results if isinstance(r, Execution)]
    refusals = [r.code for r in results if not isinstance(r, Execution)]  # type: ignore[union-attr]
    assert len(opened) == 1 and len(broker.open) == 1
    assert refusals in (["RISK_MAX_OPEN"], ["NOT_ELIGIBLE"])  # the second one never opens


async def test_a_lease_held_elsewhere_makes_a_request_wait_then_refuse(
    service, redis, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from app.execution import service as service_module

    monkeypatch.setattr(service_module, "LOCK_WAIT", 0.2)
    await redis.set(service_module.LOCK_KEY, "another-worker", ex=60)
    with pytest.raises(service_module.ExecutionRefusedError) as info:
        await service.execute("00000000-0000-4000-8000-000000000001", "user:test")
    assert info.value.code == "EXECUTION_BUSY"
    assert await redis.get(service_module.LOCK_KEY) == "another-worker"  # not ours to release


# --- E9 (M1-T07): the cap and the real risk ---------------------------------------------------


def test_the_min_lot_opt_in_is_capped() -> None:
    from app.config import MIN_LOT_RISK_CAP, Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, execution_min_lot_max_risk_percent=50)  # a typo for 0.5
    ok = Settings(_env_file=None, execution_min_lot_max_risk_percent=MIN_LOT_RISK_CAP)
    assert ok.execution_min_lot_max_risk_percent == MIN_LOT_RISK_CAP


async def test_the_risk_is_recomputed_from_the_real_fill(service, broker, sessions) -> None:  # type: ignore[no-untyped-def]
    place = broker.place_order

    async def slipped(req: Any) -> OrderResult:
        result = await place(req)
        return OrderResult(result.ticket, result.price - Decimal("1.0"), result.lots)  # worse

    broker.place_order = slipped  # type: ignore[method-assign]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    assert e.fill_price == Decimal("1999.3")
    assert e.risk_amount == risk_amount(e.lots, e.fill_price, Decimal("1995.0"), broker.spec)


# --- E13 (M1-T10): the kill switch right before the order -------------------------------------


async def test_a_kill_switch_turned_on_during_the_checks_stops_the_order(
    service, broker, sessions, redis
) -> None:  # type: ignore[no-untyped-def]
    spec = broker.symbol_spec

    async def kill_meanwhile(symbol: str) -> Any:  # the last broker call of the checks
        async with sessions() as s:
            await set_state(redis, s, active=True, actor="user:owner")
        return await spec(symbol)

    broker.symbol_spec = kill_meanwhile  # type: ignore[method-assign]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "failed" and e.error_code == "KILL_SWITCH"
    assert broker.orders == []  # nothing was sent


def _mt5(digits: int = 2) -> Any:
    sent: list[dict[str, Any]] = []

    def order_send(request: dict[str, Any]) -> Any:
        sent.append(request)
        return SimpleNamespace(retcode=10009, order=7, price=request.get("price", 0), volume=0.1,
                               deal=8, comment="done")  # fmt: skip

    position = SimpleNamespace(symbol="XAUUSD", ticket=7)
    return SimpleNamespace(
        sent=sent,
        TRADE_ACTION_DEAL=1,
        TRADE_ACTION_SLTP=6,
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        ORDER_TIME_GTC=0,
        ORDER_FILLING_FOK=0,
        ORDER_FILLING_IOC=1,
        ORDER_FILLING_RETURN=2,
        symbol_info=lambda _s: SimpleNamespace(digits=digits, point=10**-digits, filling_mode=1),
        symbol_info_tick=lambda _s: SimpleNamespace(bid=2000.123456, ask=2000.423456, time=0),
        positions_get=lambda **_: (position,),
        order_send=order_send,
        last_error=lambda: (1, "x"),
    )


async def test_prices_and_stops_are_rounded_to_the_symbols_digits() -> None:
    from app.execution.base import OrderRequest

    mt5 = _mt5(digits=2)
    broker = MT5Broker(1, "x", "Demo", mt5_module=mt5)
    await broker.place_order(
        OrderRequest(
            symbol="XAUUSD",
            side="BUY",
            lots=Decimal("0.1"),
            stop_loss=Decimal("1995.123456"),
            take_profit=Decimal("2010.987654"),
            reference="g:x",
            max_deviation=1.0,
        )
    )
    await broker.modify("7", Decimal("2001.4049999"), None)  # a trailed stop
    deal, sltp = mt5.sent
    assert (deal["price"], deal["sl"], deal["tp"]) == (2000.42, 1995.12, 2010.99)
    assert (sltp["sl"], sltp["tp"]) == (2001.4, 0.0)


# --- E12 (M1-T09): the broker's own clock -----------------------------------------------------


def test_order_times_follow_the_configured_server_offset() -> None:
    t = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    summer_ny7 = server_epoch(t)  # NY+7: UTC+3 in July
    fixed = server_epoch(t, utc_offset=2.0)  # a broker whose clock is UTC+2 all year
    assert summer_ny7 == int((t + timedelta(hours=3)).timestamp())
    assert fixed == int((t + timedelta(hours=2)).timestamp())


# --- R7 (M1-T16): a signal published while the worker was away --------------------------------


async def test_reconnecting_in_auto_mode_offers_the_signals_it_missed(
    sessions, redis, broker
) -> None:  # type: ignore[no-untyped-def]
    worker = ExecutionWorker(sessions, redis, broker, service_config())
    offered: list[dict[str, Any]] = []

    async def handle(command: dict[str, Any]) -> None:
        offered.append(command)

    worker.handle = handle  # type: ignore[method-assign]
    missed = await add_signal(sessions)
    expired = await add_signal(sessions, valid_until=datetime.now(UTC) - timedelta(minutes=1))
    done = await add_signal(sessions)
    await set_mode(sessions, "semi_auto")
    await ExecutionService(sessions, redis, broker, service_config()).execute(done, "user:test")
    assert await worker.auto_catch_up() == 0  # not in auto mode: the owner decides

    await set_mode(sessions, "auto")
    assert await worker.auto_catch_up() == 1
    assert offered == [{"op": "execute", "signal_id": missed, "actor": "auto"}]
    assert expired not in str(offered)
