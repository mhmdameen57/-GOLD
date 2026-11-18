"""P4-C: settings (P4-T24), paper account/trades/performance (P4-T25), market status, admin."""

import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import select

from app.data.repository import upsert_candles
from app.data.resample import resample
from app.data.types import Candle
from app.execution.worker import STATUS_KEY
from app.models.audit import AuditLog
from app.models.backtest import BacktestRun
from app.models.signals import Signal
from app.models.user import User
from app.signals.filters import session_filter, trading_session
from app.signals.performance import ClosedTrade, monthly, summary
from tests.unit.analysis.helpers import random_walk

MOCKS = Path(__file__).resolve().parents[4] / "frontend" / "mocks"
T0 = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)


async def add_signal(sessions, **kw) -> str:  # type: ignore[no-untyped-def]
    fields = dict(
        timeframe="M15",
        candle_time=T0,
        direction="BUY",
        entry=Decimal("2004"),
        stop_loss=Decimal("2000"),
        take_profits={"values": [2010.0, 2016.0]},
        risk_reward=Decimal("1.5"),
        confidence=Decimal("0.67"),
        strategy="london_breakout",
        votes={"items": []},
        reasons={"items": []},
        status="active",
        valid_until=T0 + timedelta(hours=1),
        lots=Decimal("0.12"),
        risk_amount=Decimal("50"),
        outcome="pending",
    )
    fields.update(kw)
    async with sessions() as s:
        sig = Signal(**fields)
        s.add(sig)
        await s.commit()
        return str(sig.id)


def entered(entry: float = 2004.3, risk: float = 4.3, **kw) -> dict:  # type: ignore[type-arg]
    return {
        "entry": entry,
        "risk": risk,
        "stop": 2000.0,
        "stage": 0,
        "remaining": 1.0,
        "realized_r": 0.0,
        "last_time": None,
        "exits": [],
        **kw,
    }


async def set_quote(redis, bid: float, ask: float, age: float = 0) -> None:  # type: ignore[no-untyped-def]
    await redis.set(
        "market:quote:XAUUSD", json.dumps({"bid": bid, "ask": ask, "time": time.time() - age})
    )


# --- Settings -------------------------------------------------------------------------------


async def test_settings_roundtrip_risk_cap_and_audit(api, sessions) -> None:  # type: ignore[no-untyped-def]
    doc = (await api.get("/api/v1/settings")).json()
    assert doc["risk_percent"] == 0.5 and doc["max_risk_percent"] == 2.0 and doc["can_edit_risk"]
    assert doc["allowed_sessions"] == ["asia", "london", "new_york"]

    too_risky = await api.put("/api/v1/settings", json={"risk_percent": 3})
    assert too_risky.status_code == 422  # P4-T24 acceptance: 3% is refused
    assert too_risky.json()["error"]["details"]["fields"][0]["loc"][-1] == "risk_percent"

    ok = await api.put(
        "/api/v1/settings",
        json={"risk_percent": 1.25, "allowed_sessions": ["london", "new_york"], "theme": "dark"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["risk_percent"] == 1.25 and body["allowed_sessions"] == ["london", "new_york"]
    assert body["theme"] == "dark"
    async with sessions() as s:
        entry = await s.scalar(select(AuditLog).where(AuditLog.action == "settings.updated"))
        assert entry is not None and entry.actor == "user:admin@test.local"
        assert entry.payload["changes"]["risk_percent"] == [0.5, 1.25]  # type: ignore[index]


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"execution_mode": "auto"}, 409, "EXECUTION_UNAVAILABLE"),
        (
            {"daily_loss_limit_percent": 5, "weekly_loss_limit_percent": 4},
            422,
            "LIMITS_INCONSISTENT",
        ),
        ({"timezone": "Mars/Olympus"}, 422, "VALIDATION_ERROR"),
        ({"allowed_sessions": []}, 422, "VALIDATION_ERROR"),
        ({"unknown": 1}, 422, "VALIDATION_ERROR"),
        ({"risk_percent": 0}, 422, "VALIDATION_ERROR"),
        ({"profit_lock_pips": 250}, 422, "LOCK_INCONSISTENT"),  # above the 200-pip trigger
        ({"profit_lock_mode": "trailing"}, 422, "VALIDATION_ERROR"),
        ({"profit_lock2_trigger_pips": 300}, 422, "LOCK_INCONSISTENT"),  # level 2 needs its lock
        (
            {"profit_lock2_trigger_pips": 150, "profit_lock2_pips": 120},  # below level 1
            422,
            "LOCK_INCONSISTENT",
        ),
        ({"profit_lock_pips": None}, 422, "VALIDATION_ERROR"),
    ],
)
async def test_settings_rejections(api, body, status, code) -> None:  # type: ignore[no-untyped-def]
    res = await api.put("/api/v1/settings", json=body)
    assert res.status_code == status and res.json()["error"]["code"] == code


async def test_profit_lock_settings(api) -> None:  # type: ignore[no-untyped-def]
    doc = (await api.get("/api/v1/settings")).json()
    assert doc["profit_lock_mode"] == "strategy" and doc["pip_size"] == 0.1
    assert (doc["profit_lock_trigger_pips"], doc["profit_lock_pips"]) == (200, 100)
    assert doc["profit_lock2_trigger_pips"] is None and doc["profit_lock_trail"] is False
    body = {
        "profit_lock_mode": "pips",
        "profit_lock_trigger_pips": 50,
        "profit_lock_pips": 0,
        "profit_lock2_trigger_pips": 100,
        "profit_lock2_pips": 50,
        "profit_lock_trail": True,
    }
    saved = (await api.put("/api/v1/settings", json=body)).json()
    assert {k: saved[k] for k in body} == body
    cleared = {"profit_lock2_trigger_pips": None, "profit_lock2_pips": None}  # level 2 off again
    saved = (await api.put("/api/v1/settings", json=cleared)).json()
    assert saved["profit_lock2_trigger_pips"] is None and saved["profit_lock2_pips"] is None


# --- Trading hours --------------------------------------------------------------------------


def test_trading_sessions_and_filter() -> None:
    at = lambda h: datetime(2026, 9, 1, h, 0, tzinfo=UTC)  # noqa: E731
    assert [trading_session(at(h)) for h in (3, 7, 11, 12, 20, 21, 23)] == [
        "asia",
        "london",
        "london",
        "new_york",
        "new_york",
        "asia",
        "asia",
    ]
    assert session_filter(at(9), ["london"]) is None
    assert session_filter(at(14), ["london"]) == "FILTER_SESSION"
    assert session_filter(at(14), []) is None


# --- Trades & account -----------------------------------------------------------------------


async def test_open_trades_marked_to_market_and_account_headroom(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await add_signal(sessions, outcome_state=entered())
    await add_signal(sessions, candle_time=T0 - timedelta(hours=1))  # not entered yet
    await add_signal(
        sessions,
        candle_time=T0 - timedelta(days=1),
        outcome="sl",
        result_r=-1.0,
        outcome_at=datetime.now(UTC) - timedelta(minutes=5),
        outcome_state=entered(remaining=0.0, realized_r=-1.0, exits=[{"price": 2000.0}]),
    )
    await add_signal(sessions, candle_time=T0 - timedelta(days=2), status="rejected")  # not a trade
    await set_quote(redis, bid=2008.6, ask=2008.9)

    open_ = (await api.get("/api/v1/trades", params={"state": "open"})).json()
    assert open_["total"] == 2
    live = next(t for t in open_["items"] if t["entered"])
    assert live["result_r"] == pytest.approx((2008.6 - 2004.3) / 4.3, abs=1e-4)
    assert live["pnl"] == pytest.approx(live["result_r"] * 50, abs=0.01)
    waiting = next(t for t in open_["items"] if not t["entered"])
    assert waiting["pnl"] is None and waiting["open_price"] == 2004.0

    closed = (await api.get("/api/v1/trades", params={"state": "closed"})).json()
    assert closed["total"] == 1 and closed["items"][0]["pnl"] == -50.0
    assert (
        closed["items"][0]["close_reason"] == "sl" and closed["items"][0]["close_price"] == 2000.0
    )

    account = (await api.get("/api/v1/account")).json()
    assert account["balance"] == 9950.0 and account["open_positions"] == 2
    assert account["floating"] == pytest.approx(50.0, abs=0.01)
    assert account["daily"]["limit"] == pytest.approx(300.0) and account["price_live"]


async def test_manual_close_needs_a_fresh_quote_and_is_audited(
    api, sessions, redis, events
) -> None:  # type: ignore[no-untyped-def]
    trade_id = await add_signal(
        sessions, outcome_state=entered(stage=1, remaining=0.5, realized_r=0.75)
    )
    waiting = await add_signal(sessions, candle_time=T0 - timedelta(hours=1))

    await set_quote(redis, 2010.0, 2010.3, age=600)  # stale
    stale = await api.post(f"/api/v1/trades/{trade_id}/close")
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "NO_PRICE"
    not_entered = await api.post(f"/api/v1/trades/{waiting}/close")
    assert not_entered.json()["error"]["code"] == "NOT_ENTERED"

    await set_quote(redis, 2006.45, 2006.75)
    res = await api.post(f"/api/v1/trades/{trade_id}/close")
    assert res.status_code == 200
    trade = res.json()
    expected_r = 0.75 + 0.5 * (2006.45 - 2004.3) / 4.3
    assert trade["close_reason"] == "manual" and trade["result_r"] == pytest.approx(
        expected_r, abs=1e-4
    )
    assert trade["pnl"] == pytest.approx(expected_r * 50, abs=0.01)
    again = await api.post(f"/api/v1/trades/{trade_id}/close")
    assert again.json()["error"]["code"] == "INVALID_STATE"
    types = [e["type"] for e in await events()]
    assert "trade.closed" in types and "signal.updated" in types
    async with sessions() as s:
        entry = await s.scalar(select(AuditLog).where(AuditLog.action == "trade.closed_manually"))
        assert entry is not None and entry.actor == "user:admin@test.local"


@pytest.fixture
async def events(redis):  # type: ignore[no-untyped-def]
    pubsub = redis.pubsub()
    await pubsub.psubscribe("events:*")
    await pubsub.get_message(timeout=0.1)

    async def drain() -> list[dict]:  # type: ignore[type-arg]
        out = []
        while m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05):
            out.append(json.loads(m["data"]))
        return out

    yield drain
    await pubsub.aclose()


# --- Performance ----------------------------------------------------------------------------


def test_performance_numbers_match_a_hand_calculation() -> None:
    d = lambda day: datetime(2026, 8, day, tzinfo=UTC)  # noqa: E731
    trades = [
        ClosedTrade(d(3), 100.0, 2.0, "london_breakout", "BUY"),
        ClosedTrade(d(20), -50.0, -1.0, "london_breakout", "SELL"),
        ClosedTrade(datetime(2026, 9, 2, tzinfo=UTC), 20.0, 0.5, "sr_bounce", "BUY"),
    ]
    s = summary(trades, 10_000)
    assert s["net_profit"] == 70 and s["win_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert s["profit_factor"] == 2.4 and s["avg_r"] == pytest.approx(0.5)
    # Equity 10000 → 10100 → 10050 → 10070: worst drop 50 from the 10100 peak.
    assert s["max_drawdown_pct"] == pytest.approx(50 / 10100 * 100, abs=1e-4)
    months = monthly(trades, 10_000)
    assert [m["month"] for m in months] == ["2026-08", "2026-09"]
    assert months[0]["net"] == 50 and months[0]["return_pct"] == 0.5
    assert months[1]["return_pct"] == pytest.approx(20 / 10050 * 100, abs=1e-4)


async def test_performance_endpoint_and_backtest_comparison(api, sessions) -> None:  # type: ignore[no-untyped-def]
    for day, r in ((1, 2.0), (2, -1.0)):
        await add_signal(
            sessions,
            candle_time=T0 + timedelta(days=day),
            outcome="tp2" if r > 0 else "sl",
            result_r=r,
            outcome_at=T0 + timedelta(days=day, hours=2),
        )
    async with sessions() as s:
        s.add(
            BacktestRun(
                strategy="london_breakout",
                status="done",
                start=T0,
                end=T0,
                params={},
                costs={},
                config={},
                metrics={"trades": 433, "win_rate": 0.46, "profit_factor": 1.18, "avg_r": 0.09},
                finished_at=T0,
            )
        )
        await s.commit()
    perf = (await api.get("/api/v1/performance")).json()
    assert perf["summary"]["trades"] == 2 and perf["summary"]["net_profit"] == 50.0
    assert [p["value"] for p in perf["equity"]] == [10000.0, 10100.0, 10050.0]
    lb = next(c for c in perf["comparison"] if c["strategy"] == "london_breakout")
    assert lb["live"]["trades"] == 2 and lb["backtest"]["profit_factor"] == 1.18


# --- Market status & admin ------------------------------------------------------------------


async def test_market_status_from_stored_candles(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    h1 = random_walk(24 * 60, seed=3)
    candles = lambda df: [  # noqa: E731
        Candle(t.to_pydatetime(), r.open, r.high, r.low, r.close, r.volume)
        for t, r in df.iterrows()
    ]
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "H1", candles(h1))
        await upsert_candles(s, "XAUUSD", "H4", candles(resample(h1, "H4")))
        await upsert_candles(s, "XAUUSD", "D1", candles(resample(h1, "D1")))
        await s.commit()
    status = (await api.get("/api/v1/market/status")).json()
    assert set(status["trend"]) == {"D1", "H4", "H1"}
    assert all(v in ("up", "down", "range") for v in status["trend"].values())
    assert status["volatility"]["level"] in ("low", "normal", "high")
    assert status["last_price"] == round(float(h1["close"].iloc[-1]), 2)
    assert status["broker_connected"] is False and status["data_stale"] is False

    # The execution worker's fresh status is what "connected" means (as on the account page).
    worker = {"at": datetime.now(UTC).isoformat(), "connected": True, "trade_allowed": True}
    await redis.set(STATUS_KEY, json.dumps(worker))
    assert (await api.get("/api/v1/market/status")).json()["broker_connected"] is True


async def test_market_structure_endpoint(api, sessions) -> None:  # type: ignore[no-untyped-def]
    h1 = random_walk(24 * 60, seed=4)
    async with sessions() as s:
        await upsert_candles(
            s,
            "XAUUSD",
            "H1",
            [
                Candle(t.to_pydatetime(), r.open, r.high, r.low, r.close, r.volume)
                for t, r in h1.iterrows()
            ],
        )
        await s.commit()
    data = (await api.get("/api/v1/market/structure", params={"tf": "H1"})).json()
    assert data["trend"] in ("up", "down", "sideways")
    assert len(data["swings"]) > 5
    kinds = [w["kind"] for w in data["swings"]]
    assert all(a != b for a, b in pairwise(kinds))  # highs and lows alternate
    assert {w["label"] for w in data["swings"][2:]} <= {"HH", "LH", "HL", "LL"}
    for z in data["zones"]:
        assert z["bottom"] <= z["centre"] <= z["top"] and z["touches"] >= 2
    empty = (await api.get("/api/v1/market/structure", params={"tf": "D1"})).json()
    assert empty["swings"] == [] and empty["trend"] is None


async def test_admin_overview_and_user_management(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await redis.set(
        "heartbeat:engine", json.dumps({"at": datetime.now(UTC).isoformat(), "note": None})
    )
    async with sessions() as s:
        other = User(email="other@example.com", password_hash="x", role="user")
        s.add(other)
        await s.commit()
        other_id = str(other.id)
    data = (await api.get("/api/v1/admin/overview")).json()
    services = {x["name"]: x["status"] for x in data["services"]}
    assert services["engine"] == "up" and services["telegram"] == "down"
    assert services["redis"] == "up"
    ai = data["ai"]  # P6: this month's AI cost, budget and which features are on
    assert ai["monthly_cost"] == 0 and ai["budget"] > 0 and ai["configured"] is False
    assert ai["features"]["macro_filter"] is False
    assert {s["name"] for s in data["data_sources"]} >= {"candles_m1", "fred", "news"}
    assert [u["email"] for u in data["users"]] == ["other@example.com"]

    res = await api.patch(f"/api/v1/admin/users/{other_id}", json={"is_active": False})
    assert res.status_code == 200 and res.json()["is_active"] is False
    res = await api.patch(f"/api/v1/admin/users/{other_id}", json={"role": "admin"})
    assert res.status_code == 200 and res.json()["role"] == "admin"
    bad = await api.patch(f"/api/v1/admin/users/{other_id}", json={"role": "owner"})
    assert bad.status_code == 422


async def test_admin_integrations_show_status_never_secrets(api, redis, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.config import get_settings

    s = get_settings()
    for field, value in (
        ("ai_provider", "openai"),
        ("ai_base_url", "https://generativelanguage.googleapis.com/v1beta/openai"),
        ("ai_api_key", "SECRET-AI-KEY"),
        ("ai_model_fast", "gemini-flash-lite-latest"),
        ("ai_model_fallback", "gemini-3.5-flash-lite, gemini-3.8-flash"),
        ("mt5_login", 16240950),
        ("mt5_server", "Headway-Real"),
        ("mt5_password", ""),
        ("fred_api_key", "SECRET-FRED"),
    ):
        monkeypatch.setattr(s, field, value)
    account = {"login": 16240950, "server": "Headway-Real", "demo": False, "balance": 11.39}
    await redis.set("mt5:account", json.dumps(account))

    res = await api.get("/api/v1/admin/overview")
    assert "SECRET" not in res.text  # key values never leave the server
    integ = res.json()["integrations"]
    assert (
        integ["ai"]["key_set"] is True
        and integ["ai"]["host"] == "generativelanguage.googleapis.com"
    )
    assert integ["ai"]["fallbacks"] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    assert integ["mt5"]["mode"] == "attach" and integ["mt5"]["matches"] is True
    assert integ["mt5"]["account"]["demo"] is False
    assert integ["keys"] == {"fred": True, "telegram": False}


async def test_admin_learning_report_on_demand(api) -> None:  # type: ignore[no-untyped-def]
    from tests.unit.api.conftest import csrf

    assert (await api.get("/api/v1/admin/overview")).json()["learning"] is None
    res = await api.post("/api/v1/admin/learning-report", headers=csrf(api))
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"generated_at", "text", "suggestions"} and body["suggestions"]
    learning = (await api.get("/api/v1/admin/overview")).json()["learning"]
    assert learning["text"] == body["text"]


# --- The mocks the UI is built against must match the API ------------------------------------


async def test_mock_fixtures_have_the_api_shape(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await add_signal(sessions, outcome_state=entered())
    trade = (await api.get("/api/v1/trades")).json()["items"][0]
    settings = (await api.get("/api/v1/settings")).json()
    status = (await api.get("/api/v1/market/status")).json()
    signal = (await api.get("/api/v1/signals")).json()["items"][0]
    for fixture, real in (
        ("trades", trade),
        ("settings", settings),
        ("market-status", status),
        ("signals", signal),
    ):
        mock = json.loads((MOCKS / f"{fixture}.json").read_text(encoding="utf-8"))
        sample = mock[0] if isinstance(mock, list) else mock
        assert set(sample) == set(real), f"{fixture}.json: {set(sample) ^ set(real)}"
