from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from app.data.repository import upsert_candles
from app.data.types import Candle
from app.models.audit import AuditLog
from app.models.signals import EngineSettings, Signal, StrategyConfig
from app.risk.kill_switch import get_state, is_active, set_state
from app.signals.account import paper_snapshot
from app.signals.config import ensure_defaults
from app.signals.lifecycle import InvalidTransitionError
from app.signals.tracking import check_health, expire_signals, update_outcomes

T0 = datetime(2024, 1, 3, 10, 0, tzinfo=UTC)


# --- Kill switch (P3-T08) ----------------------------------------------------------------------


async def test_kill_switch_roundtrip_audit_and_event(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        assert not await is_active(redis, s)
        state = await set_state(redis, s, active=True, actor="user:test", close_positions=True)
    assert state.active and state.close_positions and state.changed_by == "user:test"
    assert await is_active(redis)
    [event] = await events()
    assert (
        event["type"] == "killswitch.changed"
        and event["channel"] == "system"
        and event["data"]["active"]
    )
    async with sessions() as s:
        [log] = (await s.scalars(select(AuditLog))).all()
        assert log.action == "killswitch.activated" and log.actor == "user:test"
        off = await set_state(redis, s, active=False, actor="user:test", close_positions=True)
    assert not off.active and not off.close_positions  # close_positions only applies to activation


async def test_kill_switch_survives_redis_restart(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test")
    await redis.flushall()
    assert not await is_active(redis)  # Redis alone forgot it…
    async with sessions() as s:
        assert (await get_state(redis, s)).active  # …the DB remembers, and re-seeds Redis
    assert await is_active(redis)


async def test_db_wins_over_a_stale_redis_copy(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await set_state(redis, s, active=True, actor="user:test")
    # Redis restored from an old snapshot says "off": the engine (with a session) must see "on".
    await redis.set("system:kill_switch", '{"active": false}')
    async with sessions() as s:
        assert await is_active(redis, s)
    assert await is_active(redis)  # and the cache was repaired


class _DownRedis:
    async def get(self, *_: object) -> None:
        raise RedisConnectionError("down")

    async def set(self, *_: object, **__: object) -> None:
        raise RedisConnectionError("down")

    async def publish(self, *_: object) -> None:  # pragma: no cover - never reached
        raise RedisConnectionError("down")


async def test_kill_switch_works_without_redis(sessions) -> None:  # type: ignore[no-untyped-def]
    down = _DownRedis()
    async with sessions() as s:
        state = await set_state(down, s, active=True, actor="user:test")  # type: ignore[arg-type]
        assert state.active
    async with sessions() as s:
        assert (await get_state(down, s)).active  # type: ignore[arg-type]


# --- Expiry, outcomes, paper account, health ------------------------------------------------


async def add_signal(sessions, **kw):  # type: ignore[no-untyped-def]
    fields = dict(
        timeframe="M15",
        candle_time=T0,
        direction="BUY",
        entry=Decimal("100"),
        stop_loss=Decimal("99"),
        take_profits={"values": [101.5, 103.0]},
        risk_reward=Decimal("1.5"),
        confidence=Decimal("0.7"),
        strategy="london_breakout",
        votes={"items": []},
        reasons={"items": []},
        status="active",
        valid_until=T0 + timedelta(hours=1),
        lots=Decimal("0.5"),
        risk_amount=Decimal("50"),
        outcome="pending",
    )
    fields.update(kw)
    async with sessions() as s:
        sig = Signal(**fields)
        s.add(sig)
        await s.commit()
        return sig.id


async def add_m1(sessions, start, rows):  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await upsert_candles(
            s,
            "XAUUSD",
            "M1",
            [
                Candle(start + timedelta(minutes=i), o, h, lo, c, 1)
                for i, (o, h, lo, c) in enumerate(rows)
            ],
        )
        await s.commit()


async def test_expiry(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    async with sessions() as s:
        assert await expire_signals(s, redis, T0 + timedelta(minutes=59)) == 0
        assert await expire_signals(s, redis, T0 + timedelta(hours=1)) == 1
        assert (await s.get(Signal, sid)).status == "expired"  # type: ignore[union-attr]
    assert [e["type"] for e in await events()] == ["signal.updated"]


async def test_cannot_expire_a_non_active_signal(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    from app.signals.lifecycle import check_transition

    with pytest.raises(InvalidTransitionError):
        check_transition("rejected", "expired")


async def test_outcome_tracking_is_incremental(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    first_bar = T0 + timedelta(minutes=15)  # the signal bar (M15) closes at 10:15
    await add_m1(sessions, first_bar, [(100, 101.6, 99.9, 101.4)])  # TP1 → partial
    async with sessions() as s:
        assert await update_outcomes(s, redis, "XAUUSD", first_bar + timedelta(minutes=1)) == []
        sig = await s.get(Signal, sid)
        assert sig.outcome == "pending" and sig.outcome_state["stage"] == 1  # type: ignore[union-attr,index]

    await add_m1(
        sessions, first_bar + timedelta(minutes=1), [(101.4, 101.5, 99.9, 100.1)]
    )  # back to BE
    async with sessions() as s:
        assert await update_outcomes(s, redis, "XAUUSD", first_bar + timedelta(minutes=2)) == [
            "london_breakout"
        ]
        sig = await s.get(Signal, sid)
    # A buy fills at the ask: 100 + 0.30 spread → risk 1.30; half closed at TP1 101.5 (+1.20),
    # half at break-even → 0.5 × 1.2 / 1.3 = 0.4615 R.
    assert sig.outcome == "be" and sig.result_r == pytest.approx(0.5 * 1.2 / 1.3, abs=1e-4)  # type: ignore[union-attr]
    assert [e["data"]["outcome"] for e in await events() if e["type"] == "signal.updated"] == ["be"]

    # Paper account: +0.4615R × $50 risk ≈ +$23.08 realised; nothing open any more.
    async with sessions() as s:
        await ensure_defaults(s)
        snap = await paper_snapshot(
            s, await s.get(EngineSettings, 1), first_bar + timedelta(minutes=5)
        )  # type: ignore[arg-type]
    assert float(snap.realized_today) == pytest.approx(23.075, abs=0.01)
    assert float(snap.balance) == pytest.approx(10023.075, abs=0.01)
    assert snap.open_positions == 0


async def test_pending_counts_as_open_position(sessions) -> None:  # type: ignore[no-untyped-def]
    await add_signal(sessions)
    await add_signal(
        sessions,
        candle_time=T0 + timedelta(minutes=15),
        status="rejected",
        outcome="none",
        lots=None,
        risk_amount=None,
    )
    async with sessions() as s:
        await ensure_defaults(s)
        snap = await paper_snapshot(s, await s.get(EngineSettings, 1), T0)  # type: ignore[arg-type]
    assert snap.open_positions == 1 and snap.balance == Decimal("10000")


async def test_health_disables_execution_once_and_recovers(sessions, redis, events) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await ensure_defaults(s)
        cfg = await s.get(StrategyConfig, "london_breakout")
        cfg.execution_enabled = True  # type: ignore[union-attr]
        await s.commit()
    for i in range(40):  # 25 losers, 15 break-even-ish winners → PF 0.45
        r = -1.0 if i < 25 else 0.75
        await add_signal(
            sessions,
            candle_time=T0 + timedelta(minutes=15 * i),
            outcome="sl" if r < 0 else "be",
            result_r=r,
            outcome_at=T0 + timedelta(minutes=15 * i + 5),
        )
    async with sessions() as s:
        await check_health(s, redis, "london_breakout")
        await check_health(s, redis, "london_breakout")  # no duplicate alert
        cfg = await s.get(StrategyConfig, "london_breakout")
    assert not cfg.execution_enabled and cfg.disabled_reason == "HEALTH_PF"  # type: ignore[union-attr]
    alerts = [e for e in await events() if e["channel"] == "system"]
    assert [a["type"] for a in alerts] == ["strategy.unhealthy"]
    assert alerts[0]["data"]["profit_factor"] == pytest.approx(0.45)

    for i in range(40):  # a strong run pushes the rolling window back above 1.0
        await add_signal(
            sessions,
            candle_time=T0 + timedelta(days=1, minutes=15 * i),
            outcome="tp2",
            result_r=2.25,
            outcome_at=T0 + timedelta(days=1, minutes=15 * i + 5),
        )
    async with sessions() as s:
        await check_health(s, redis, "london_breakout")
    assert [e["type"] for e in await events()] == ["strategy.recovered"]
