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


async def test_account_follows_the_connected_broker(api, redis) -> None:  # type: ignore[no-untyped-def]
    paper = (await api.get("/api/v1/account")).json()
    assert paper["mode"] == "paper" and paper["balance"] == 10_000
    await broker_up(redis, demo=False, account="7@Real", balance=10.01, equity=9.5)
    live = (await api.get("/api/v1/account")).json()
    assert (live["mode"], live["broker_account"]) == ("live", "7@Real")
    assert (live["balance"], live["equity"], live["floating"]) == (10.01, 9.5, -0.51)
    assert live["daily"]["limit"] == round(10.01 * live["daily"]["percent"] / 100, 2)
    assert live["daily"]["used"] == 0.51  # the floating loss counts against today's limit
    await broker_up(redis, at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(), balance=1)
    assert (await api.get("/api/v1/account")).json()["mode"] == "paper"  # stale: worker gone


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


async def add_execution(sessions, sid, **kw) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    fields = (
        dict(
            signal_id=sid,
            actor="auto",
            broker="mt5",
            account="7@Real",
            symbol="XAUUSD",
            side="BUY",
            status="open",
            lots=Decimal("0.2"),
            remaining_lots=Decimal("0.2"),
            fill_price=Decimal("2001"),
            requested_price=Decimal("2000"),
            stop_loss=Decimal("1995"),
            tp1=Decimal("2010"),
            ticket="900",
            opened_at=now,
        )
        | kw
    )
    async with sessions() as s:
        s.add(Execution(**fields))
        await s.commit()


async def test_trades_and_performance_show_the_broker_account(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    open_id = await add_signal(sessions, status="open", candle_time=datetime.now(UTC))
    await add_execution(sessions, open_id)
    done_id = await add_signal(
        sessions, status="closed", candle_time=datetime.now(UTC) - timedelta(hours=2)
    )
    await add_execution(
        sessions,
        done_id,
        status="closed",
        ticket="901",
        remaining_lots=Decimal(0),
        pnl=Decimal("-60"),
        closed_at=datetime.now(UTC),
        close_reason="broker",
    )
    # another account's execution never shows
    # (a minute apart: two now() calls can share a Windows clock tick → unique-key clash)
    other = await add_signal(
        sessions, status="open", candle_time=datetime.now(UTC) - timedelta(minutes=1)
    )
    await add_execution(sessions, other, account="1@Old", ticket="902")

    assert (await api.get("/api/v1/trades")).json()["source"] == "paper"  # no worker yet
    assert (await api.get("/api/v1/trades/external")).json()["items"] == []
    by_hand = {"ticket": "55", "symbol": "XAUUSD", "direction": "BUY", "lot": 0.1, "pnl": 4.2}
    await broker_up(
        redis,
        demo=False,
        account="7@Real",
        balance=11_940,
        equity=11_950,
        prop={},
        external=[by_hand],
    )
    # positions opened outside the platform: listed as the worker saw them
    ext = (await api.get("/api/v1/trades/external")).json()
    assert ext["items"] == [by_hand] and ext["account"] == "7@Real" and ext["mode"] == "live"
    open_ = (await api.get("/api/v1/trades", params={"state": "open"})).json()
    assert open_["source"] == "broker" and open_["mode"] == "live"
    [t] = open_["items"]
    assert (t["id"], t["ticket"], t["lot"], t["open_price"]) == (str(open_id), "900", 0.2, 2001.0)
    assert t["risk_amount"] == 120.0 and t["take_profit"] == 2010.0  # 0.2 lot × 6.00 × 100
    [c] = (await api.get("/api/v1/trades", params={"state": "closed"})).json()["items"]
    assert (c["pnl"], c["result_r"], c["close_reason"]) == (-60.0, -0.5, "broker")

    perf = (await api.get("/api/v1/performance")).json()
    assert perf["mode"] == "live" and perf["summary"]["trades"] == 1
    assert perf["initial_balance"] == 12_000  # today's balance less the closed results
    assert (await api.get("/api/v1/account")).json()["prop"] == {}

    # closing a real position queues it for the worker, even when the paper twin is over
    r = await api.post(f"/api/v1/trades/{open_id}/close", headers=csrf(api))
    assert r.status_code == 200 and r.json()["close_requested"] is True
    command = json.loads(await redis.lpop(COMMANDS_KEY))
    assert command["op"] == "close" and command["actor"] == "user:admin@test.local"


async def test_closing_a_resting_order_cancels_it(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions, status="executed", entry_type="LIMIT", entry=Decimal("1990"))
    await add_execution(
        sessions,
        sid,
        status="pending",
        fill_price=None,
        opened_at=None,
        requested_price=Decimal("1990"),
        details={"resting": True, "kind": "LIMIT"},
    )
    await broker_up(redis, demo=False, account="7@Real", balance=10_000, equity=10_000)
    [t] = (await api.get("/api/v1/trades", params={"state": "open"})).json()["items"]
    assert t["entered"] is False  # waiting at the broker, not a position yet
    r = await api.post(f"/api/v1/trades/{sid}/close", headers=csrf(api))
    assert r.status_code == 200 and r.json()["cancel_requested"] is True
    command = json.loads(await redis.lpop(COMMANDS_KEY))
    assert command["op"] == "cancel" and command["actor"] == "user:admin@test.local"


async def test_performance_leaves_out_unknown_results_and_starts_each_range_right(  # type: ignore[no-untyped-def]
    api, sessions, redis, monkeypatch
) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "prop_initial_balance", 0.0)  # whatever .env says
    now = datetime.now(UTC)
    results = [(-50, now - timedelta(days=20)), (None, now - timedelta(days=3)), (80, now)]
    for i, (pnl, at) in enumerate(results):
        sid = await add_signal(sessions, status="closed", candle_time=at - timedelta(minutes=i))
        await add_execution(
            sessions,
            sid,
            status="closed",
            ticket=f"7{i}",
            remaining_lots=Decimal(0),
            pnl=Decimal(pnl) if pnl is not None else None,
            closed_at=at,
            close_reason="broker",
        )
    await broker_up(redis, demo=False, account="7@Real", balance=12_130, equity=12_130)

    perf = (await api.get("/api/v1/performance")).json()
    # the trade without a P/L is not a flat trade: out of the numbers, counted apart
    assert perf["summary"]["trades"] == 2 and perf["summary"]["win_rate"] == 0.5
    assert perf["unknown_pnl"] == 1 and perf["outside_pnl"] is None
    assert perf["initial_balance"] == 12_100  # 12 130 less the platform's +30

    week = await api.get("/api/v1/performance", params={"from": _iso(now - timedelta(days=7))})
    week = week.json()
    assert week["summary"]["trades"] == 1 and week["unknown_pnl"] == 1
    assert week["initial_balance"] == 12_050  # what the trade 20 days ago left
    assert week["equity"][0]["value"] == 12_050 and week["equity"][-1]["value"] == 12_130

    # a funded account's starting balance is known: the rest came from outside the platform
    monkeypatch.setattr(get_settings(), "prop_initial_balance", 12_000.0)
    funded = (await api.get("/api/v1/performance")).json()
    assert funded["initial_balance"] == 12_000 and funded["outside_pnl"] == 100.0


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")
