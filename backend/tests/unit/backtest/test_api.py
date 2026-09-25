import uuid

import pandas as pd
import pytest

from app.api.v1.backtests import get_enqueuer
from app.backtest.runner import execute_run
from app.data.repository import upsert_candles
from app.data.resample import frame_to_candles, resample
from app.db import get_session
from tests.unit.analysis.helpers import random_walk


@pytest.fixture
async def api(app, client, sessions):  # type: ignore[no-untyped-def]
    queued: list[uuid.UUID] = []

    async def session_override():  # type: ignore[no-untyped-def]
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_enqueuer] = lambda: queued.append
    # ~14 months of hourly history (H1 + H4 + D1 + W1) in the test database.
    h1 = random_walk(24 * 30 * 14, seed=21)
    h1.index = pd.date_range("2023-01-02", periods=len(h1), freq="1h", tz="UTC", name="time")
    async with sessions() as s:
        for tf, frame in (
            ("H1", h1),
            ("H4", resample(h1, "H4")),
            ("D1", resample(h1, "D1")),
            ("W1", resample(h1, "W1")),
        ):
            await upsert_candles(s, "XAUUSD", tf, frame_to_candles(frame))  # type: ignore[arg-type]
        await s.commit()
    client.queued = queued
    client.sessions = sessions
    return client


async def test_strategies_endpoint(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.get("/api/v1/strategies")
    by_name = {s["name"]: s for s in res.json()}
    tp = by_name["trend_pullback"]
    assert tp["timeframe"] == "H1" and tp["higher_timeframes"] == ["H4"]
    assert tp["defaults"]["rsi_low"] == 40.0
    assert "rsi_low" in tp["params_schema"]["properties"]


async def test_backtest_lifecycle(api) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "trend_pullback",
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": {"risk_percent": 1.5},
    }
    res = await api.post("/api/v1/backtests", json=body)
    assert res.status_code == 202, res.text
    run_id = uuid.UUID(res.json()["id"])
    assert res.json()["status"] == "queued" and api.queued == [run_id]

    pending = await api.get(f"/api/v1/backtests/{run_id}")
    assert pending.headers["retry-after"] == "2"

    await execute_run(api.sessions, run_id)
    detail = (await api.get(f"/api/v1/backtests/{run_id}")).json()
    assert detail["status"] == "done", detail["error"]
    assert detail["config"]["risk_percent"] == 1.5
    assert detail["costs"]["spread_normal"] == 0.30
    m = detail["metrics"]
    assert m["trades"] == detail["trade_count"] > 0
    assert set(m) >= {"profit_factor", "win_rate", "max_drawdown_pct", "sharpe", "avg_r"}
    assert len(detail["equity"]["t"]) == len(detail["equity"]["v"]) == m["trades"] + 1

    page = (await api.get(f"/api/v1/backtests/{run_id}/trades", params={"limit": 2})).json()
    assert page["total"] == m["trades"] and len(page["items"]) == min(2, m["trades"])
    first = page["items"][0]
    assert first["signal_time"] >= "2023-05-01"
    assert {"entry_price", "stop_loss", "exits", "r_multiple", "reasons"} <= set(first)

    elig = detail["eligibility"]
    assert set(elig["checks"]) == {"profit_factor", "max_drawdown_pct", "trades"}
    assert elig["passed"] == all(c["ok"] for c in elig["checks"].values())

    listing = (await api.get("/api/v1/backtests")).json()
    assert listing[0]["id"] == str(run_id)


async def test_walk_forward_run(api) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "trend_pullback",
        "mode": "walk_forward",
        "start": "2023-01-02T00:00:00Z",
        "end": "2024-02-25T00:00:00Z",
        "grid": {"rsi_low": [35, 40]},
        "test_months": 1,
    }
    run_id = uuid.UUID((await api.post("/api/v1/backtests", json=body)).json()["id"])
    await execute_run(api.sessions, run_id)
    detail = (await api.get(f"/api/v1/backtests/{run_id}")).json()
    assert detail["status"] == "done", detail["error"]
    assert detail["mode"] == "walk_forward"
    assert len(detail["windows"]) == 1
    assert detail["windows"][0]["test_start"] == "2024-01-02"
    assert detail["grid"] == {"values": {"rsi_low": [35, 40]}, "train_months": 12, "test_months": 1}


@pytest.mark.parametrize(
    ("patch", "fragment"),
    [
        ({"strategy": "nope"}, "unknown strategy"),
        ({"params": {"typo": 1}}, "typo"),
        ({"config": {"risk_percent": 3}}, "risk_percent"),
        ({"end": "2022-01-01T00:00:00Z"}, "end must be after start"),
        ({"mode": "walk_forward", "grid": {"rsi_low": list(range(51))}}, "overfitting"),
    ],
)
async def test_validation(api, patch, fragment) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "trend_pullback",
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-01-01T00:00:00Z",
        **patch,
    }
    res = await api.post("/api/v1/backtests", json=body)
    assert res.status_code == 422
    assert fragment in res.text
    assert api.queued == []


async def test_run_without_data_fails_cleanly(api) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "london_breakout",
        "start": "2023-05-01T00:00:00Z",
        "end": "2023-06-01T00:00:00Z",
    }
    run_id = uuid.UUID((await api.post("/api/v1/backtests", json=body)).json()["id"])
    await execute_run(api.sessions, run_id)
    detail = (await api.get(f"/api/v1/backtests/{run_id}")).json()
    assert detail["status"] == "failed"
    assert "No M15 candles" in detail["error"]


async def test_unknown_backtest_is_404(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.get(f"/api/v1/backtests/{uuid.uuid4()}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "NOT_FOUND"


async def test_indicators_and_levels(api) -> None:  # type: ignore[no-untyped-def]
    ind = (await api.get("/api/v1/indicators", params={"tf": "H1", "limit": 50})).json()
    assert ind["columns"][:2] == ["time", "ema20"] and len(ind["rows"]) == 50
    ema200 = ind["columns"].index("ema200")
    assert all(r[ema200] is not None for r in ind["rows"])  # warmed up

    lv = (await api.get("/api/v1/levels", params={"tf": "H4"})).json()
    assert lv["levels"] and all(x["kind"] in ("support", "resistance") for x in lv["levels"])
    assert set(lv["pivots"]) == {"daily", "weekly"}
    assert lv["pivots"]["daily"]["S1"] < lv["pivots"]["daily"]["P"] < lv["pivots"]["daily"]["R1"]
