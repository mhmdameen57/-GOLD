"""Pending LIMIT/STOP orders: resting at the broker, or waiting on the platform
(app.execution.pending) — against the in-memory broker."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.execution.base import touched
from app.execution.monitor import Monitor
from app.execution.pending import pending_reason
from app.execution.worker import ExecutionWorker
from app.models.execution import Execution
from app.models.signals import Signal
from app.risk.kill_switch import set_state
from tests.unit.execution.test_execution import (
    add_signal,
    get,
    refused,
    service_config,
    set_mode,
)


async def pending(sessions, trigger: str = "broker", **kw) -> str:  # type: ignore[no-untyped-def]
    """A BUY LIMIT at 1990 (the market is 2000.0/2000.3), stop 1985, targets 2000/2010."""
    kind = kw.pop("entry_type", "LIMIT")
    fields = dict(
        entry_type=kind,
        entry=Decimal("1990"),
        stop_loss=Decimal("1985"),
        take_profits={"values": [2000.0, 2010.0]},
        risk_reward=Decimal("3"),
        strategy="claude_manual",
        reasons={"items": [pending_reason(kind, trigger)]},  # type: ignore[arg-type]
        outcome="none",
    )
    return await add_signal(sessions, **(fields | kw))


async def set_valid_until(sessions, signal_id: str, when: datetime) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        sig = await s.get(Signal, _uuid(signal_id))
        sig.valid_until = when
        await s.commit()


def _uuid(value: str):  # type: ignore[no-untyped-def]
    import uuid

    return uuid.UUID(value)


@pytest.mark.parametrize(
    ("side", "kind", "bid", "ask", "level", "hit"),
    [
        ("BUY", "LIMIT", 1989.7, 1990.0, 1990.0, True),  # buys at the ask, at or below
        ("BUY", "LIMIT", 1990.0, 1990.3, 1990.0, False),
        ("BUY", "STOP", 2009.7, 2010.0, 2010.0, True),
        ("BUY", "STOP", 2009.0, 2009.3, 2010.0, False),
        ("SELL", "LIMIT", 2010.0, 2010.3, 2010.0, True),  # sells at the bid, at or above
        ("SELL", "LIMIT", 2009.9, 2010.2, 2010.0, False),
        ("SELL", "STOP", 1990.0, 1990.3, 1990.0, True),
        ("SELL", "STOP", 1990.1, 1990.4, 1990.0, False),
    ],
)
def test_touched(side, kind, bid, ask, level, hit) -> None:  # type: ignore[no-untyped-def]
    assert touched(side, kind, bid, ask, level) is hit


# --- resting at the broker ---------------------------------------------------------------------


async def test_limit_rests_at_the_broker_sized_at_its_entry(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    sid = await pending(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "pending" and e.ticket in broker.resting and broker.open == {}
    req = broker.orders[0]
    assert (req.kind, req.price, req.stop_loss, req.take_profit) == (
        "LIMIT",
        Decimal("1990"),
        Decimal("1985"),
        Decimal("2010.0"),
    )
    assert req.expires_at is not None
    # 0.5 % of 10 000 over the 5.00 stop from the entry (not from the quote) → 0.10 lots
    assert e.lots == Decimal("0.10") and e.requested_price == Decimal("1990")
    assert e.details["resting"] and e.details["kind"] == "LIMIT"
    assert (await get(sessions, Signal, e.signal_id)).status == "executed"


async def test_entry_already_reached_is_refused(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    sid = await pending(sessions, entry=Decimal("2001"), stop_loss=Decimal("1996"))
    assert await refused(service, sid) == "PRICE_MOVED"  # a BUY LIMIT above the ask
    assert broker.orders == []


async def test_fill_is_adopted_then_managed_like_any_trade(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await pending(sessions), "user:test")
    monitor = Monitor(service)
    assert (await monitor.run_once())["adopted"] == 0  # still resting
    broker.set_price(1989.7)  # the ask touches 1990
    assert (await monitor.run_once())["adopted"] == 1
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "open" and e.fill_price == Decimal("1990") and e.ticket in broker.open
    assert (await get(sessions, Signal, e.signal_id)).status == "open"
    broker.set_price(2000.5)  # TP1: half closed, stop to break-even
    assert (await monitor.run_once())["partial"] == 1
    assert broker.open[e.ticket].sl == Decimal("1990")


async def test_expired_order_is_removed(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    sid = await pending(sessions)
    e = await service.execute(sid, "user:test")
    await set_valid_until(sessions, sid, datetime.now(UTC) - timedelta(seconds=1))
    assert (await Monitor(service).run_once())["cancelled"] == 1
    assert broker.resting == {}
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "failed" and e.error_code == "ORDER_EXPIRED"
    signal = await get(sessions, Signal, e.signal_id)
    assert signal.status == "cancelled" and signal.reject_reason == "ORDER_EXPIRED"


async def test_kill_switch_removes_resting_orders(service, sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await pending(sessions), "user:test")
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test")  # even without closing
    assert (await Monitor(service).run_once())["cancelled"] == 1
    assert broker.resting == {}
    assert (await get(sessions, Execution, e.signal_id)).error_code == "ORDER_KILL_SWITCH"


async def test_order_deleted_in_the_terminal(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await pending(sessions), "user:test")
    broker.resting.clear()
    assert (await Monitor(service).run_once())["cancelled"] == 1
    assert (await get(sessions, Execution, e.signal_id)).error_code == "ORDER_CANCELLED"


async def test_filled_and_stopped_out_while_away(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await service.execute(await pending(sessions), "user:test")
    broker.set_price(1989.7)  # fills at 1990 ...
    broker.set_price(1984.0)  # ... and the broker's stop closes it before the next pass
    assert (await Monitor(service).run_once())["closed"] == 1
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "closed" and e.pnl is not None and e.pnl < 0
    assert (await get(sessions, Signal, e.signal_id)).status == "closed"


async def test_unknown_answer_finds_the_resting_order(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.fail_next = ["UNKNOWN"]
    sid = await pending(sessions)
    e = await service.execute(sid, "user:test")
    assert e.status == "pending" and not (e.details or {}).get("resting")
    broker.fail_next = []
    req = broker.orders[0]
    await broker.place_order(req)  # it did reach the server
    await Monitor(service).run_once()
    e = await get(sessions, Execution, e.signal_id)
    assert e.status == "pending" and e.details["resting"] and e.ticket in broker.resting


async def test_resting_orders_count_as_open_trades(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await service.execute(await pending(sessions), "user:test")
    await service.execute(await pending(sessions), "user:test")
    # max_open_trades = 2: a third order could fill on top of them
    assert await refused(service, await pending(sessions)) == "RISK_MAX_OPEN"


async def test_cancel_command(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "semi_auto")
    worker = ExecutionWorker(sessions, redis, broker, service_config())
    sid = await pending(sessions)
    await worker.handle({"op": "execute", "signal_id": sid, "actor": "user:test"})
    e = await get(sessions, Execution, _uuid(sid))
    await worker.handle({"op": "cancel", "execution_id": str(e.id), "actor": "user:test"})
    e = await get(sessions, Execution, _uuid(sid))
    assert e.status == "failed" and e.error_code == "ORDER_CANCELLED" and broker.resting == {}
    # a second cancel (or one for a filled order) does nothing
    await worker.handle({"op": "cancel", "execution_id": str(e.id), "actor": "user:test"})


# --- waiting on the platform -------------------------------------------------------------------


async def test_platform_order_executes_at_market_when_touched(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    sid = await pending(sessions, trigger="platform")
    monitor = Monitor(service)
    assert (await monitor.run_once())["triggered"] == 0
    assert broker.orders == []  # nothing at the broker while it waits
    broker.set_price(1989.8)  # ask 1990.1: not yet
    assert (await monitor.run_once())["triggered"] == 0
    broker.set_price(1989.6)  # ask 1989.9: touched
    assert (await monitor.run_once())["triggered"] == 1
    e = await get(sessions, Execution, _uuid(sid))
    assert e.status == "open" and e.actor == "system:trigger" and e.ticket in broker.open
    assert broker.orders[0].kind == "MARKET"
    assert (await monitor.run_once())["triggered"] == 0  # once


async def test_platform_order_refused_at_the_trigger_is_cancelled(  # type: ignore[no-untyped-def]
    service, sessions, redis, broker
) -> None:
    sid = await pending(sessions, trigger="platform")
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test")
    broker.set_price(1989.6)
    monitor = Monitor(service)
    assert (await monitor.run_once())["triggered"] == 1
    signal = await get(sessions, Signal, _uuid(sid))
    assert signal.status == "cancelled" and signal.reject_reason == "KILL_SWITCH"
    assert (await monitor.run_once())["triggered"] == 0  # never retried
    assert broker.orders == []


async def test_expired_platform_order_never_triggers(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    sid = await pending(sessions, trigger="platform")
    await set_valid_until(sessions, sid, datetime.now(UTC) - timedelta(seconds=1))
    broker.set_price(1989.6)
    assert (await Monitor(service).run_once())["triggered"] == 0
    assert broker.orders == []
