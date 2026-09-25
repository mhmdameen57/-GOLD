"""P5 execution endpoints: requests are queued for the worker, never sent from the API."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.execution.worker import COMMANDS_KEY, STATUS_KEY
from app.models.execution import Execution
from app.models.signals import Signal
from app.signals.config import load_settings
from tests.unit.api.conftest import csrf


async def broker_up(redis, **kw) -> None:  # type: ignore[no-untyped-def]
    status = {
        "at": datetime.now(UTC).isoformat(),
        "connected": True,
        "trade_allowed": True,
        "demo": True,
        "account": "1@Demo",
    } | kw
    await redis.set(STATUS_KEY, json.dumps(status))


async def add_signal(sessions, **kw) -> uuid.UUID:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    fields = (
        dict(
            timeframe="M15",
            candle_time=now,
            direction="BUY",
            entry=Decimal("2000"),
            stop_loss=Decimal("1995"),
            take_profits={"values": [2010.0]},
            risk_reward=Decimal("2"),
            confidence=Decimal("0.7"),
            strategy="london_breakout",
            votes={"items": []},
            reasons={"items": []},
            status="active",
            valid_until=now + timedelta(hours=1),
        )
        | kw
    )
    async with sessions() as s:
        sig = Signal(**fields)
        s.add(sig)
        await s.commit()
        return sig.id


async def set_mode(sessions, mode: str) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await load_settings(s)).execution_mode = mode
        await s.commit()


async def test_status_reports_mode_and_broker(api, redis) -> None:  # type: ignore[no-untyped-def]
    r = await api.get("/api/v1/execution/status")
    assert r.status_code == 200
    assert r.json()["mode"] == "signals_only" and r.json()["broker"]["ready"] is False
    await broker_up(redis)
    assert (await api.get("/api/v1/execution/status")).json()["broker"]["ready"] is True
    await broker_up(redis, at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat())
    assert (await api.get("/api/v1/execution/status")).json()["broker"]["ready"] is False


async def test_execute_queues_a_command(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    r = await api.post(f"/api/v1/signals/{sid}/execute", headers=csrf(api))
    assert r.status_code == 409 and r.json()["error"]["code"] == "EXECUTION_DISABLED"

    await set_mode(sessions, "semi_auto")
    r = await api.post(f"/api/v1/signals/{sid}/execute", headers=csrf(api))
    assert r.status_code == 409 and r.json()["error"]["code"] == "BROKER_DISCONNECTED"

    await broker_up(redis)
    r = await api.post(f"/api/v1/signals/{sid}/execute", headers=csrf(api))
    assert r.status_code == 202 and r.json()["queued"] is True
    command = json.loads(await redis.lpop(COMMANDS_KEY))
    assert command == {"op": "execute", "signal_id": str(sid), "actor": "user:admin@test.local"}


async def test_execute_returns_existing_execution(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions, status="open")
    async with sessions() as s:
        s.add(
            Execution(
                signal_id=sid,
                actor="user:x",
                broker="fake",
                symbol="XAUUSD",
                side="BUY",
                status="open",
                lots=Decimal("0.1"),
                stop_loss=Decimal("1995"),
                ticket="42",
            )
        )
        await s.commit()
    r = await api.post(f"/api/v1/signals/{sid}/execute", headers=csrf(api))
    assert r.status_code == 202 and r.json()["execution"]["ticket"] == "42"
    assert await redis.llen(COMMANDS_KEY) == 0
    items = (await api.get("/api/v1/executions")).json()["items"]
    assert [e["ticket"] for e in items] == ["42"]


async def test_inactive_signal_cannot_be_executed(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await set_mode(sessions, "semi_auto")
    await broker_up(redis)
    sid = await add_signal(sessions, status="expired")
    r = await api.post(f"/api/v1/signals/{sid}/execute", headers=csrf(api))
    assert r.status_code == 409 and r.json()["error"]["code"] == "SIGNAL_NOT_ACTIVE"


async def test_execution_mode_needs_a_ready_broker(api, redis) -> None:  # type: ignore[no-untyped-def]
    r = await api.put("/api/v1/settings", json={"execution_mode": "semi_auto"}, headers=csrf(api))
    assert r.status_code == 409 and r.json()["error"]["code"] == "EXECUTION_UNAVAILABLE"
    await broker_up(redis, trade_allowed=False)  # investor password
    r = await api.put("/api/v1/settings", json={"execution_mode": "semi_auto"}, headers=csrf(api))
    assert r.status_code == 409
    await broker_up(redis)
    r = await api.put("/api/v1/settings", json={"execution_mode": "semi_auto"}, headers=csrf(api))
    assert r.status_code == 200 and r.json()["execution_mode"] == "semi_auto"
    r = await api.put(
        "/api/v1/settings", json={"execution_mode": "signals_only"}, headers=csrf(api)
    )
    assert r.status_code == 200 and r.json()["execution_mode"] == "signals_only"


async def test_auto_execution_switch_needs_eligibility(api) -> None:  # type: ignore[no-untyped-def]
    r = await api.get("/api/v1/strategy-configs/london_breakout/eligibility")
    assert r.status_code == 200
    body = r.json()
    assert body["eligible"] is False
    assert {c["key"] for c in body["criteria"]} == {"enabled", "not_disabled", "proven", "healthy"}
    proven = next(c for c in body["criteria"] if c["key"] == "proven")
    assert proven["value"]["track_record"]["trades"] == 0  # forward-test gate: 100 needed
    r = await api.put(
        "/api/v1/strategy-configs/london_breakout",
        json={"execution_enabled": True},
        headers=csrf(api),
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_ELIGIBLE"
    r = await api.put(
        "/api/v1/strategy-configs/london_breakout",
        json={"execution_enabled": False},
        headers=csrf(api),
    )
    assert r.status_code == 200
