"""P5-T10: execution service + monitor against the in-memory broker (chaos scenarios)."""

import itertools
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import fakeredis
import pytest
from sqlalchemy import select

from app.execution import monitor as monitor_module
from app.execution.base import OrderRequest
from app.execution.fake import FakeBroker
from app.execution.monitor import Monitor
from app.execution.mt5 import reference_of
from app.execution.service import ExecutionRefusedError, ExecutionService
from app.execution.worker import COMMANDS_KEY, STATUS_KEY, ExecutionWorker, write_status
from app.models.audit import AuditLog
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import set_state
from app.signals.config import load_settings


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
    return ExecutionService(sessions, redis, broker)


async def set_mode(sessions, mode: str) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await load_settings(s)).execution_mode = mode
        await s.commit()


_candles = itertools.count()


async def add_signal(sessions, **kw) -> str:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    fields = dict(
        timeframe="M15",
        candle_time=now - timedelta(minutes=15 * next(_candles)),  # one signal per candle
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
    fields.update(kw)
    async with sessions() as s:
        sig = Signal(**fields)
        s.add(sig)
        await s.commit()
        return str(sig.id)


async def get(sessions, model, id_):  # type: ignore[no-untyped-def]
    async with sessions() as s:
        if model is Execution:
            return await s.scalar(select(Execution).where(Execution.signal_id == id_))
        return await s.get(model, id_)


async def refused(service, signal_id, actor="user:test") -> str:  # type: ignore[no-untyped-def]
    with pytest.raises(ExecutionRefusedError) as info:
        await service.execute(signal_id, actor)
    return info.value.code


# --- opening -----------------------------------------------------------------------------------


async def test_execute_opens_one_position_with_stop(service, broker, sessions) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "open" and e.ticket in broker.open
    order = broker.orders[0]
    assert order.stop_loss == Decimal("1995.0") and order.take_profit == Decimal("2020.0")
    assert order.reference == reference_of(sid)
    # 0.5 % of 10 000 over a 5.30 stop on 100 oz/lot → 0.09 lots
    assert e.lots == Decimal("0.09") and e.tp1 == Decimal("2010.0")
    signal = await get(sessions, Signal, e.signal_id)
    assert signal.status == "open"


async def test_double_execute_sends_one_order(service, broker, sessions) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    first = await service.execute(sid, "user:a")
    second = await service.execute(sid, "telegram:b")
    assert first.id == second.id
    assert len(broker.orders) == 1


async def test_signals_only_mode_refuses(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "signals_only")
    assert await refused(service, await add_signal(sessions)) == "EXECUTION_DISABLED"
    assert broker.orders == []


async def test_kill_switch_refuses(service, sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test")
    assert await refused(service, await add_signal(sessions)) == "KILL_SWITCH"
    assert broker.orders == []


async def test_auto_refuses_strategy_that_is_not_eligible(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "auto")
    # no passing backtest and execution_enabled off → never sent automatically
    assert await refused(service, await add_signal(sessions), actor="auto") == "NOT_ELIGIBLE"


async def test_inactive_or_expired_signal_refused(service, sessions) -> None:  # type: ignore[no-untyped-def]
    assert await refused(service, await add_signal(sessions, status="closed")) == (
        "SIGNAL_NOT_ACTIVE"
    )
    past = datetime.now(UTC) - timedelta(minutes=1)
    assert await refused(service, await add_signal(sessions, valid_until=past)) == (
        "SIGNAL_EXPIRED"
    )


async def test_investor_password_cannot_trade(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.trade_allowed = False  # what MT5 reports when logged in with the investor password
    assert await refused(service, await add_signal(sessions)) == "TRADE_DISABLED"
    assert broker.orders == []


async def test_real_money_account_refused(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.demo = False
    assert await refused(service, await add_signal(sessions)) == "LIVE_NOT_ALLOWED"
    assert broker.orders == []


async def test_price_moved_too_far_refused(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.bid = 2002.5  # ask 2002.8: 2.5 from the entry > 30 % of the 5.3 stop
    assert await refused(service, await add_signal(sessions)) == "PRICE_MOVED"
    broker.bid = 1994.0  # already beyond the stop
    assert await refused(service, await add_signal(sessions)) == "PRICE_MOVED"


async def test_disconnected_broker_refused(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.connected = False
    assert await refused(service, await add_signal(sessions)) == "BROKER_DISCONNECTED"


async def test_live_risk_limits_apply(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await service.execute(await add_signal(sessions), "user:test")
    await service.execute(await add_signal(sessions), "user:test")
    # max_open_trades = 2 on the live account
    assert await refused(service, await add_signal(sessions)) == "RISK_MAX_OPEN"


async def test_broker_rejection_marks_failed(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.fail_next = ["NO_MONEY"]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "failed" and e.error_code == "NO_MONEY"
    assert (await get(sessions, Signal, e.signal_id)).status == "failed"
    # the same signal is not retried by a second click
    again = await service.execute(sid, "user:test")
    assert again.id == e.id and len(broker.orders) == 1


# --- unknown results and reconciliation ----------------------------------------------------------


async def test_unknown_result_is_adopted_when_the_position_exists(
    service, sessions, broker
) -> None:  # type: ignore[no-untyped-def]
    broker.fail_next = ["UNKNOWN"]
    sid = await add_signal(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "pending"
    # the order did reach the server although the answer was lost
    await broker.place_order(
        OrderRequest("XAUUSD", "BUY", Decimal("0.18"), Decimal("1995"), None, reference_of(sid), 1)
    )
    counts = await Monitor(service).run_once()
    assert counts["adopted"] == 1 and counts["orphans"] == 0
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "open" and e.ticket in broker.open


async def test_unknown_result_fails_after_grace_without_position(  # type: ignore[no-untyped-def]
    service, sessions, broker, monkeypatch
) -> None:
    broker.fail_next = ["UNKNOWN"]
    e = await service.execute(await add_signal(sessions), "user:test")
    assert (await Monitor(service).run_once())["failed"] == 0  # still inside the grace period
    monkeypatch.setattr(monitor_module, "UNKNOWN_GRACE", timedelta(0))
    assert (await Monitor(service).run_once())["failed"] == 1
    assert (await get(sessions, Execution, e.signal_id)).status == "failed"
    assert (await get(sessions, Signal, e.signal_id)).status == "failed"


# --- management --------------------------------------------------------------------------------


async def test_tp1_partial_then_break_even_stop(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await add_signal(sessions), "user:test")
    monitor = Monitor(service)
    broker.set_price(2010.5)
    assert (await monitor.run_once())["partial"] == 1
    e = await get(sessions, Execution, e.signal_id)
    assert e.stage == 1 and e.status == "partial"
    # half of 0.09 rounded down to the 0.01 step: 0.04 closed, 0.05 left
    assert e.remaining_lots == Decimal("0.05") and broker.open[e.ticket].lots == Decimal("0.05")
    assert broker.open[e.ticket].sl == e.fill_price == e.stop_loss
    assert (await get(sessions, Signal, e.signal_id)).status == "partially_closed"
    assert (await monitor.run_once())["partial"] == 0  # only once

    broker.set_price(2000.0)  # back to break-even: the broker's stop closes the rest
    assert (await monitor.run_once())["closed"] == 1
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "closed" and e.close_reason == "broker"
    assert e.pnl == broker.closed_pnl[e.ticket] and e.pnl > 0  # the half banked at TP1
    assert (await get(sessions, Signal, e.signal_id)).status == "closed"


async def test_stop_loss_hit_records_the_loss(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await add_signal(sessions), "user:test")
    broker.set_price(1994.9)
    assert (await Monitor(service).run_once())["closed"] == 1
    e = await get(sessions, Execution, e.signal_id)
    assert e.pnl is not None and e.pnl < 0
    # the realized loss now counts in the live daily limit
    async with sessions() as s:
        from app.execution.service import live_snapshot

        snap, _ = await live_snapshot(s, broker, datetime.now(UTC))
    assert snap.realized_today == e.pnl and snap.open_positions == 0


async def test_restart_keeps_managing_open_position(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "semi_auto")
    first = ExecutionService(sessions, redis, broker)
    e = await first.execute(await add_signal(sessions), "user:test")
    # process restarts: a fresh service/monitor only has the database and the broker
    restarted = Monitor(ExecutionService(sessions, redis, FakeBroker()))
    restarted.service.broker = broker
    counts = await restarted.run_once()
    assert counts == {
        "adopted": 0,
        "partial": 0,
        "closed": 0,
        "failed": 0,
        "orphans": 0,
        "killed": 0,
    }
    broker.set_price(2010.5)
    assert (await restarted.run_once())["partial"] == 1
    assert (await get(sessions, Execution, e.signal_id)).stage == 1


async def test_orphan_position_reported_not_touched(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    await broker.place_order(
        OrderRequest("XAUUSD", "SELL", Decimal("0.01"), Decimal("2010"), None, "g:ffff", 1)
    )
    counts = await Monitor(service).run_once()
    assert counts["orphans"] == 1 and len(broker.open) == 1


async def test_kill_switch_closes_all_positions_once(service, sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    a = await service.execute(await add_signal(sessions), "user:test")
    b = await service.execute(await add_signal(sessions), "user:test")
    assert len(broker.open) == 2
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test", close_positions=True)
    monitor = Monitor(service)
    assert (await monitor.run_once())["killed"] == 2
    assert broker.open == {}
    assert (await monitor.run_once())["closed"] == 2  # recorded on the next pass
    for e in (a, b):
        row = await get(sessions, Execution, e.signal_id)
        assert row.status == "closed" and row.close_reason == "kill_switch"
    assert (await monitor.run_once())["killed"] == 0
    async with sessions() as s:
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert "execution.kill_close" in actions and "execution.opened" in actions


# --- worker --------------------------------------------------------------------------------------


async def test_worker_commands_and_status(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "semi_auto")
    worker = ExecutionWorker(sessions, redis, broker, service_config())
    sid = await add_signal(sessions)
    await worker.handle({"op": "execute", "signal_id": sid, "actor": "telegram:1"})
    e = await get(sessions, Execution, _uuid(sid))
    assert e.status == "open" and e.actor == "telegram:1"
    await worker.handle({"op": "close", "execution_id": str(e.id), "actor": "user:test"})
    e = await get(sessions, Execution, _uuid(sid))
    assert e.status == "closed" and e.close_reason == "manual"
    # a refused command is logged, it does not crash the worker
    await worker.handle({"op": "execute", "signal_id": sid, "actor": "user:test"})
    await redis.rpush(COMMANDS_KEY, "not json")

    await write_status(redis, broker)
    status = json.loads(await redis.get(STATUS_KEY))
    assert status["connected"] and status["demo"] and status["trade_allowed"]
    assert status["account"] == "1001@Fake-Demo"
    broker.connected = False
    await write_status(redis, broker)
    assert json.loads(await redis.get(STATUS_KEY))["connected"] is False


def service_config():  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig

    return ExecutionConfig()


def _uuid(value: str):  # type: ignore[no-untyped-def]
    import uuid

    return uuid.UUID(value)


# --- AI scalper: demo forward test, no fixed final target, trailing after TP1 ---------------------


async def _enable_auto(sessions, name: str) -> None:  # type: ignore[no-untyped-def]
    from app.models.signals import StrategyConfig
    from app.signals.config import ensure_defaults

    async with sessions() as s:
        await ensure_defaults(s)
        cfg = await s.get(StrategyConfig, name)
        cfg.enabled, cfg.execution_enabled = True, True
        await s.commit()
    await set_mode(sessions, "auto")


async def test_ai_scalper_auto_executes_on_demo_without_track_record(
    service, sessions, broker
) -> None:  # type: ignore[no-untyped-def]
    await _enable_auto(sessions, "ai_scalper")
    sid = await add_signal(sessions, strategy="ai_scalper")
    e = await service.execute(sid, "auto")
    assert e.status == "open"
    assert broker.orders[0].take_profit is None  # no fixed final target at the broker
    assert broker.orders[0].stop_loss == Decimal("1995.0")  # the stop is always attached
    assert e.tp1 == Decimal("2010.0") and e.details["trail"] is True


async def test_ai_scalper_auto_refused_on_a_real_account(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig

    await _enable_auto(sessions, "ai_scalper")
    broker.demo = False
    live = ExecutionService(sessions, redis, broker, ExecutionConfig(allow_live=True))
    assert await refused(live, await add_signal(sessions, strategy="ai_scalper"), "auto") == (
        "NOT_ELIGIBLE"
    )
    assert broker.orders == []


async def test_other_strategies_still_need_proof_for_auto(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await _enable_auto(sessions, "london_breakout")
    assert await refused(service, await add_signal(sessions), "auto") == "NOT_ELIGIBLE"


async def test_stop_trails_after_tp1_and_never_loosens(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    await _enable_auto(sessions, "ai_scalper")
    e = await service.execute(await add_signal(sessions, strategy="ai_scalper"), "auto")
    risk = Decimal(str(e.details["risk"]))  # 5.30
    monitor = Monitor(service)
    broker.set_price(2010.5)  # TP1: half closed, stop to break-even
    assert (await monitor.run_once())["partial"] == 1
    broker.set_price(2020.0)  # +: the stop follows at 1 R behind the bid
    await monitor.run_once()
    row = await get(sessions, Execution, e.signal_id)
    assert row.stop_loss == Decimal("2020.0") - risk
    assert broker.open[row.ticket].sl == row.stop_loss
    broker.set_price(2016.0)  # pull-back above the stop: the stop does not move back
    await monitor.run_once()
    assert (await get(sessions, Execution, e.signal_id)).stop_loss == Decimal("2020.0") - risk
    broker.set_price(2013.0)  # through the trailed stop: closed in profit
    assert (await monitor.run_once())["closed"] == 1
    row = await get(sessions, Execution, e.signal_id)
    assert row.status == "closed" and row.pnl > 0
