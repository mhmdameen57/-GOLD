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
from app.execution.base import BrokerPosition, OrderRequest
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


async def test_target_at_the_minimum_rr_executes_despite_the_spread(  # type: ignore[no-untyped-def]
    service, sessions, broker
) -> None:
    async with sessions() as s:
        min_rr = float((await load_settings(s)).min_risk_reward)
    broker.bid = 2000.3  # ask 2000.6: above the entry by the spread, within the allowed drift
    tp1 = 2000.3 + min_rr * 5.3
    sid = await add_signal(sessions, take_profits={"values": [tp1, tp1 + 10]})
    assert (await service.execute(sid, "user:test")).status == "open"


async def test_a_trailing_strategy_is_judged_on_tp1_at_its_own_minimum(service, sessions) -> None:  # type: ignore[no-untyped-def]
    """S4-2: ai_scalper's rest trails with no target, so its plan is TP1's R against 0.8 R
    (Strategy.min_risk_reward), never a blend with a nominal TP2."""
    tp1 = 2000.3 + 0.8 * 5.3
    sid = await add_signal(
        sessions,
        strategy="ai_scalper",
        timeframe="M5",
        take_profits={"values": [tp1, tp1 + 10]},
        risk_reward=Decimal("0.80"),
    )
    assert (await service.execute(sid, "user:test")).status == "open"
    short = await add_signal(
        sessions, strategy="ai_scalper", timeframe="M5", risk_reward=Decimal("0.70")
    )
    assert await refused(service, short) == "RISK_MIN_RR"
    # Any other strategy still meets the account's minimum.
    async with sessions() as s:
        min_rr = (await load_settings(s)).min_risk_reward
    low = await add_signal(sessions, risk_reward=min_rr - Decimal("0.1"))
    assert await refused(service, low) == "RISK_MIN_RR"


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


async def _set_rules(sessions, name: str, rules: dict) -> None:  # type: ignore[no-untyped-def,type-arg]
    from app.models.signals import StrategyConfig
    from app.signals.config import ensure_defaults

    async with sessions() as s:
        await ensure_defaults(s)
        (await s.get(StrategyConfig, name)).rules = rules
        await s.commit()


async def test_the_settings_pages_rules_shape_the_next_live_trade(
    service, sessions, broker
) -> None:  # type: ignore[no-untyped-def]
    """Live rules changed on the settings page (app.strategies.rules): the part closed at TP1
    is the stored one, fixed in the trade when it opens."""
    await _set_rules(sessions, "london_breakout", {"partial_fraction": 0.7})
    e = await service.execute(await add_signal(sessions), "user:test")
    assert e.details["partial_fraction"] == 0.7 and e.details["exit_mode"] == "partial"
    await _set_rules(sessions, "london_breakout", {})  # a later change leaves it as it opened
    broker.set_price(2010.5)
    assert (await Monitor(service).run_once())["partial"] == 1
    e = await get(sessions, Execution, e.signal_id)
    # 70 % of 0.09 rounded down to the 0.01 step: 0.06 closed, 0.03 left
    assert e.remaining_lots == Decimal("0.03")


@pytest.mark.parametrize(("mode", "target"), [("tp1", "2010.0"), ("tp2", "2020.0")])
async def test_one_target_exits_send_the_whole_trade_to_it(  # type: ignore[no-untyped-def]
    service, sessions, broker, mode, target
) -> None:
    await _set_rules(sessions, "london_breakout", {"exit_mode": mode})
    e = await service.execute(await add_signal(sessions), "user:test")
    assert broker.orders[0].take_profit == Decimal(target) and e.tp1 is None
    broker.set_price(2010.5)
    assert (await Monitor(service).run_once())["partial"] == 0  # no TP1 step


async def test_the_settings_pages_time_stop_closes_a_live_trade(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    await _set_rules(sessions, "london_breakout", {"time_stop_bars": 2})
    e = await service.execute(await add_signal(sessions), "user:test")
    assert e.details["time_stop_bars"] == 2
    async with sessions() as s:
        row = await s.scalar(select(Execution).where(Execution.id == e.id))
        row.opened_at = datetime.now(UTC) - timedelta(minutes=31)  # two M15 bars ago
        await s.commit()
    assert (await Monitor(service).run_once())["timeout"] == 1


async def test_profit_locked_before_tp1_and_kept_at_tp1(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    # london_breakout: stop to entry + 0.5 R once +1.25 R (engine_overrides)
    e = await service.execute(await add_signal(sessions), "user:test")
    fill, initial = e.fill_price, Decimal("1995.0")
    risk = fill - initial
    monitor = Monitor(service)
    broker.set_price(float(fill + risk))  # +1 R: not yet
    await monitor.run_once()
    assert (await get(sessions, Execution, e.signal_id)).stop_loss == initial

    broker.set_price(float(fill + Decimal("1.3") * risk))  # +1.3 R, below TP1
    await monitor.run_once()
    row = await get(sessions, Execution, e.signal_id)
    locked = (fill + Decimal("0.5") * risk).quantize(Decimal("0.01"))
    assert row.stage == 0 and row.stop_loss == locked
    assert broker.open[row.ticket].sl == locked
    async with sessions() as s:
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert "execution.profit_locked" in actions

    broker.set_price(2010.5)  # TP1: half closed, the locked stop is kept
    assert (await monitor.run_once())["partial"] == 1
    row = await get(sessions, Execution, e.signal_id)
    assert row.stop_loss == locked and broker.open[row.ticket].sl == locked

    broker.set_price(float(locked) - 0.5)  # back through it: the rest closes in profit
    assert (await monitor.run_once())["closed"] == 1
    assert (await get(sessions, Execution, e.signal_id)).pnl > 0


async def test_profit_lock_not_reached_never_rounds_the_stop(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    # A 3-decimal stop (1995.378) is 1995.38 at the broker: "tightening" it to 1995.38 is a
    # no-op MT5 refuses (10025), which took the live worker down and missed the next signal.
    e = await service.execute(
        await add_signal(sessions, stop_loss=Decimal("1995.378")), "user:test"
    )
    modified: list[Decimal] = []

    async def modify(ticket: str, sl: Decimal, tp: Decimal | None) -> None:
        modified.append(sl)

    broker.modify = modify  # type: ignore[method-assign]
    broker.set_price(float(e.fill_price) + 0.5)  # in profit, far below the +1.25 R trigger
    await Monitor(service).run_once()
    assert modified == []
    assert (await get(sessions, Execution, e.signal_id)).stop_loss == Decimal("1995.378")


async def test_profit_lock_in_pips_from_the_settings(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        st = await load_settings(s)
        st.profit_lock_mode, st.profit_lock_trigger_pips, st.profit_lock_pips = "pips", 50, 20
        await s.commit()
    e = await service.execute(await add_signal(sessions), "user:test")
    assert e.details["profit_lock"] == {"levels": [[50, 20]], "unit": "pips", "trail": False}
    broker.set_price(float(e.fill_price) + 5.2)  # 52 pips in profit, below TP1
    await Monitor(service).run_once()
    row = await get(sessions, Execution, e.signal_id)
    assert row.stop_loss == (e.fill_price + Decimal("2.0")).quantize(Decimal("0.01"))  # +20 pips

    async with sessions() as s:  # a change applies to trades opened after it
        (await load_settings(s)).profit_lock_mode = "off"
        await s.commit()
    broker.set_price(float(e.fill_price) - 0.3)  # back to the entry for the next signal
    later = await service.execute(await add_signal(sessions), "user:test")
    assert later.details["profit_lock"] is None
    assert (await get(sessions, Execution, e.signal_id)).details["profit_lock"]["unit"] == "pips"


async def test_two_level_ladder_steps_the_stop_live(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:  # +20 pips → entry, +40 → +20, then +20 per 20 more
        st = await load_settings(s)
        st.profit_lock_mode = "pips"
        st.profit_lock_trigger_pips, st.profit_lock_pips = 20, 0
        st.profit_lock2_trigger_pips, st.profit_lock2_pips = 40, 20
        st.profit_lock_trail = True
        await s.commit()
    e = await service.execute(await add_signal(sessions), "user:test")
    fill, monitor = e.fill_price, Monitor(service)

    async def stop_at(profit_pips: float) -> Decimal:
        broker.set_price(float(fill) + profit_pips / 10)
        await monitor.run_once()
        return (await get(sessions, Execution, e.signal_id)).stop_loss

    assert await stop_at(25) == fill  # level 1: the entry
    assert await stop_at(45) == fill + Decimal("2.0")  # level 2: +20 pips
    assert await stop_at(65) == fill + Decimal("4.0")  # one step: +40 pips
    assert await stop_at(50) == fill + Decimal("4.0")  # pull-back: never loosens
    assert broker.open[e.ticket].sl == fill + Decimal("4.0")


async def test_time_stop_closes_a_trade_that_never_reached_tp1(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    # ai_scalper: 36 M5 bars (3 h) without TP1 → closed at market, as in the backtest.
    sid = await add_signal(sessions, strategy="ai_scalper", timeframe="M5")
    e = await service.execute(sid, "user:test")
    monitor = Monitor(service)
    assert (await monitor.run_once())["timeout"] == 0  # just opened
    async with sessions() as s:
        row = await s.get(Execution, e.id)
        row.opened_at = datetime.now(UTC) - timedelta(hours=3, minutes=1)
        await s.commit()
    assert (await monitor.run_once())["timeout"] == 1
    assert e.ticket not in broker.open
    assert (await monitor.run_once())["closed"] == 1  # recorded once the position is gone
    row = await get(sessions, Execution, e.signal_id)
    assert row.status == "closed" and row.close_reason == "timeout"
    async with sessions() as s:
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert "execution.time_stop" in actions


async def test_no_time_stop_without_one_or_after_tp1(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    old = datetime.now(UTC) - timedelta(days=1)
    plain = await service.execute(await add_signal(sessions), "user:test")  # london_breakout
    scalp = await service.execute(
        await add_signal(sessions, strategy="ai_scalper", timeframe="M5"), "user:test"
    )
    async with sessions() as s:
        for e in (plain, scalp):
            row = await s.get(Execution, e.id)
            row.opened_at = old
        (await s.get(Execution, scalp.id)).stage = 1  # TP1 taken: the trailing stop manages it
        await s.commit()
    assert (await Monitor(service).run_once())["timeout"] == 0
    assert plain.ticket in broker.open and scalp.ticket in broker.open


async def test_ai_close_command_records_its_reason_and_respects_the_stage(  # type: ignore[no-untyped-def]
    service, sessions, broker
) -> None:
    from app.execution.worker import close_execution

    first = await service.execute(await add_signal(sessions), "user:test")
    await close_execution(service, sessions, str(first.id), "ai:trade_manager", "ai_exit", 0)
    assert first.ticket not in broker.open
    assert (await get(sessions, Execution, first.signal_id)).close_reason == "ai_exit"

    second = await service.execute(await add_signal(sessions), "user:test")
    async with sessions() as s:
        (await s.get(Execution, second.id)).stage = 1  # TP1 was taken before the command ran
        await s.commit()
    await close_execution(service, sessions, str(second.id), "ai:trade_manager", "ai_exit", 0)
    assert second.ticket in broker.open  # skipped: the model judged a trade before TP1

    await close_execution(service, sessions, str(second.id), "user:x", "anything")
    assert (await get(sessions, Execution, second.signal_id)).close_reason == "manual"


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
        "prop": 0,
        "timeout": 0,
        "triggered": 0,
        "cancelled": 0,
        "settled": 0,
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
    assert status["account"] == "1001@Fake-Demo" and status["external"] == []
    # a position opened by hand in the terminal is reported for the trades page
    broker.external = [
        BrokerPosition(
            "77",
            "XAUUSD",
            "SELL",
            Decimal("0.05"),
            Decimal("2001"),
            None,
            None,
            Decimal("-3.5"),
            "",
            datetime(2026, 10, 5, 9, 0, tzinfo=UTC),
        )
    ]
    await write_status(redis, broker)
    [ext] = json.loads(await redis.get(STATUS_KEY))["external"]
    assert (ext["ticket"], ext["direction"], ext["lot"], ext["pnl"]) == ("77", "SELL", 0.05, -3.5)
    assert ext["stop_loss"] is None and ext["opened_at"] == "2026-10-05T09:00:00+00:00"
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
        # As the owner's switch does (api/v1/signals.py): turning it on clears the reason.
        cfg.enabled, cfg.execution_enabled, cfg.disabled_reason = True, True, None
        await s.commit()
    await set_mode(sessions, "auto")


async def test_ai_scalper_failed_its_gate_and_is_off_by_default(service, sessions) -> None:  # type: ignore[no-untyped-def]
    """M0-D4 (docs/reports/ai-scalper-s1-2026-12-16.md): disabled with FAILED_ROBUSTNESS, so
    even with auto execution switched on it sends nothing until the owner turns it on."""
    from app.models.signals import StrategyConfig
    from app.signals.config import ensure_defaults

    async with sessions() as s:
        await ensure_defaults(s)
        cfg = await s.get(StrategyConfig, "ai_scalper")
        assert (cfg.enabled, cfg.disabled_reason) == (False, "FAILED_ROBUSTNESS")
        cfg.execution_enabled = True
        await s.commit()
    await set_mode(sessions, "auto")
    sid = await add_signal(sessions, strategy="ai_scalper")
    assert await refused(service, sid, "auto") == "NOT_ELIGIBLE"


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


async def test_ai_scalper_on_a_real_account_when_opted_in(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig

    await _enable_auto(sessions, "ai_scalper")
    broker.demo = False
    config = ExecutionConfig(allow_live=True, live_unproven=("ai_scalper",))
    live = ExecutionService(sessions, redis, broker, config)
    assert (await live.execute(await add_signal(sessions, strategy="ai_scalper"), "auto")).ticket
    # the opt-in names strategies: anything else unproven is still demo only
    assert await refused(live, await add_signal(sessions), "auto") == "NOT_ELIGIBLE"


async def test_min_lot_opt_in_for_a_small_account(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig

    await set_mode(sessions, "semi_auto")
    broker.balance = Decimal("10")  # 0.5 % = 0.05; the minimum lot risks 0.01 × 5.30 × 100 = 5.30
    strict = ExecutionService(sessions, redis, broker)
    assert await refused(strict, await add_signal(sessions)) == "RISK_BELOW_MIN_LOT"
    tight = ExecutionService(sessions, redis, broker, ExecutionConfig(min_lot_max_risk_percent=50))
    # 5.30 > 50 % of the 10 equity → still refused
    assert await refused(tight, await add_signal(sessions)) == "RISK_BELOW_MIN_LOT"
    small = ExecutionService(sessions, redis, broker, ExecutionConfig(min_lot_max_risk_percent=60))
    e = await small.execute(await add_signal(sessions), "user:test")
    assert e.lots == Decimal("0.01") and e.risk_amount == Decimal("5.30")
    async with sessions() as s:
        row = await s.scalar(select(AuditLog).where(AuditLog.action == "execution.requested"))
    assert row.payload["min_lot_override"] is True
    # the loss limits still apply: the spread of that open trade (0.30) is past 1.5 % of 10
    assert await refused(small, await add_signal(sessions)) == "RISK_DAILY_LIMIT"


async def test_other_strategies_still_need_proof_for_auto(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await _enable_auto(sessions, "london_breakout")
    assert await refused(service, await add_signal(sessions), "auto") == "NOT_ELIGIBLE"


async def test_owner_opt_in_auto_executes_an_unproven_strategy_live(
    sessions, redis, broker
) -> None:  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig
    from app.models.signals import StrategyConfig

    await _enable_auto(sessions, "london_breakout")
    broker.demo = False
    config = ExecutionConfig(allow_live=True, live_unproven=("london_breakout",))
    live = ExecutionService(sessions, redis, broker, config)
    assert (await live.execute(await add_signal(sessions), "auto")).ticket
    # the opt-in skips the proof only: a strategy switched off still never executes
    async with sessions() as s:
        (await s.get(StrategyConfig, "london_breakout")).disabled_reason = "user"
        await s.commit()
    assert await refused(live, await add_signal(sessions), "auto") == "NOT_ELIGIBLE"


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


# --- funded account (app.risk.prop) ---------------------------------------------------------------


def prop_service(sessions, redis, broker, daily="0", total="0", buffer="0"):  # type: ignore[no-untyped-def]
    from app.execution.service import ExecutionConfig
    from app.risk.prop import PropRules

    rules = PropRules(Decimal(10_000), Decimal(daily), Decimal(total), Decimal(buffer))
    return ExecutionService(sessions, redis, broker, ExecutionConfig(prop=rules))


def test_prop_caps_stop_short_of_the_firm_limits() -> None:
    from app.risk.prop import PropRules, PropState, breach

    rules = PropRules(Decimal(12_000), Decimal(2_400), Decimal(4_800))
    assert (rules.daily_cap, rules.total_cap) == (Decimal(1_920), Decimal(3_840))
    # 1,000 lost on closed trades today and 920 floating: the daily cap, from the day's start
    state = PropState(Decimal(11_000), Decimal(10_080), Decimal(-1_000), Decimal(0))
    assert breach(rules, state) == "PROP_DAILY_LIMIT"
    assert breach(rules, PropState(Decimal(8_160), Decimal(8_160), Decimal(0), Decimal(0))) == (
        "PROP_TOTAL_LIMIT"  # 3,840 below the initial balance, whatever happened today
    )


async def test_prop_refuses_a_trade_whose_worst_case_crosses_the_daily_cap(  # type: ignore[no-untyped-def]
    sessions, redis, broker
) -> None:
    await set_mode(sessions, "semi_auto")
    svc = prop_service(sessions, redis, broker, daily="100", total="1000", buffer="20")  # cap 80
    assert (await svc.execute(await add_signal(sessions), "user:test")).risk_amount == Decimal(
        "47.70"
    )
    # spread 2.70 + the open stop 45.00 + this trade's 47.70 > 80
    assert await refused(svc, await add_signal(sessions)) == "PROP_DAILY_LIMIT"
    assert len(broker.orders) == 1


async def test_prop_refuses_while_a_position_has_no_stop(sessions, redis, broker) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "semi_auto")
    svc = prop_service(sessions, redis, broker, daily="1000")
    e = await svc.execute(await add_signal(sessions), "user:test")
    broker.open[e.ticket].sl = None  # removed by hand in the terminal
    assert await refused(svc, await add_signal(sessions)) == "PROP_NO_STOP"


async def test_prop_total_cap_closes_every_position_and_turns_the_kill_switch_on(  # type: ignore[no-untyped-def]
    sessions, redis, broker
) -> None:
    from app.risk.kill_switch import get_state

    await set_mode(sessions, "semi_auto")
    svc = prop_service(sessions, redis, broker, total="100")
    e = await svc.execute(await add_signal(sessions), "user:test")  # 0.09 lots
    manual = OrderRequest("XAUUSD", "BUY", Decimal("0.2"), Decimal("1990"), None, "", 1.0)
    await broker.place_order(manual)  # opened by hand: the firm counts it too
    monitor = Monitor(svc)
    assert (await monitor.run_once())["prop"] == 0
    broker.set_price(1995.5)  # -43.20 and -96.00: past the 100 total cap, no stop hit
    assert (await monitor.run_once())["prop"] == 2
    assert broker.open == {}
    async with sessions() as s:
        assert (await get_state(redis, s)).active
    await monitor.run_once()
    row = await get(sessions, Execution, e.signal_id)
    assert row.status == "closed" and row.close_reason == "prop_limit"
    async with sessions() as s:
        audit_row = await s.scalar(
            select(AuditLog).where(AuditLog.action == "execution.prop_limit")
        )
    assert audit_row.reason == "PROP_TOTAL_LIMIT" and audit_row.payload["closed"] == 2


def test_prop_consistency_caps_the_day_so_it_cannot_dominate_the_score() -> None:
    from app.risk.prop import PropRules, PropState, check_new_trade, day_profit_cap

    rules = PropRules(
        Decimal(12_000), Decimal(2_400), Decimal(4_800), Decimal(20), Decimal(35), Decimal(240)
    )

    def first_day(equity: str) -> PropState:  # nothing earned before, no trade closed today
        return PropState(Decimal(12_000), Decimal(equity), Decimal(0), Decimal(0))

    # first day: no profit yet to compare with → the floor; 100 of the 240 earned so far
    assert day_profit_cap(rules, first_day("12000")) == Decimal(240)
    assert check_new_trade(rules, first_day("12100"), Decimal(60)) is None
    # 1,300 earned before today: today may add 35/65 × 1,300 = 700 (700 / 2,000 = 35 %)
    before = PropState(Decimal(13_300), Decimal(13_300), Decimal(0), Decimal(0))
    assert day_profit_cap(rules, before) == Decimal(700)
    today = PropState(Decimal(13_700), Decimal(14_000), Decimal(400), Decimal(0))  # +700
    assert check_new_trade(rules, today, Decimal(60)) == "PROP_CONSISTENCY"
    # off by default
    assert day_profit_cap(PropRules(Decimal(12_000), Decimal(1), Decimal(1)), before) is None


async def test_prop_target_locks_the_phase_and_only_a_min_lot_makes_a_missing_day(  # type: ignore[no-untyped-def]
    sessions, redis, broker
) -> None:
    from app.execution.service import ExecutionConfig
    from app.risk.prop import PropRules

    await set_mode(sessions, "semi_auto")
    rules = PropRules(
        Decimal(10_000), Decimal(1_000), Decimal(0), profit_target=Decimal(100), min_trading_days=2
    )
    svc = ExecutionService(sessions, redis, broker, ExecutionConfig(prop=rules))
    e = await svc.execute(await add_signal(sessions), "user:test")  # 0.09 lots from 2000.30
    monitor = Monitor(svc)
    broker.set_price(2012.0)  # +105.30: the target, on the first trading day
    assert (await monitor.run_once())["prop"] == 1 and broker.open == {}  # locked in
    await monitor.run_once()
    assert (await get(sessions, Execution, e.signal_id)).close_reason == "prop_target"

    def near() -> dict[str, object]:  # a signal at today's price
        return dict(
            entry=Decimal("2012.3"), stop_loss=Decimal("2007"), take_profits={"values": [2022.0]}
        )

    # traded today already: nothing more to do today
    assert await refused(svc, await add_signal(sessions, **near())) == "PROP_TARGET_REACHED"
    # the next day still has to count: one minimum-lot trade
    broker.days_traded = {datetime.now(UTC).date() - timedelta(days=3)}
    assert (await svc.execute(await add_signal(sessions, **near()), "user:test")).lots == (
        Decimal("0.01")
    )
    assert await refused(svc, await add_signal(sessions, **near())) == "PROP_TARGET_REACHED"
