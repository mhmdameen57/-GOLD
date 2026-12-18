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


async def test_add_intrabar_reads_m1_in_batches(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from app.backtest import runner

    monkeypatch.setattr(runner, "INTRABAR_BATCH", 7)  # several batches for 30 rows
    m1 = random_walk(30, seed=3)
    m1.index = pd.date_range("2024-03-04 10:00", periods=30, freq="1min", tz="UTC", name="time")
    async with sessions() as s:
        await upsert_candles(s, "XAUUSD", "M1", frame_to_candles(m1))  # type: ignore[arg-type]
        await s.commit()
        frames: dict = {}  # type: ignore[type-arg]
        start, end = datetime(2024, 3, 4, tzinfo=UTC), datetime(2024, 3, 5, tzinfo=UTC)
        await runner.add_intrabar(s, frames, "XAUUSD", start, end)
        empty: dict = {}  # type: ignore[type-arg]
        await runner.add_intrabar(s, empty, "XAUUSD", datetime(2020, 1, 1, tzinfo=UTC), start)
    got = frames["M1"]
    assert list(got.columns) == ["open", "high", "low"] and len(got) == 30
    assert got.index.equals(m1.index)
    assert got["high"].to_numpy() == pytest.approx(m1["high"].to_numpy())
    assert "M1" not in empty  # no M1 there: bars keep their own high/low


async def test_strategies_endpoint(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.get("/api/v1/strategies")
    by_name = {s["name"]: s for s in res.json()}
    tp = by_name["trend_pullback"]
    assert tp["timeframe"] == "H1" and tp["higher_timeframes"] == ["H4"]
    assert tp["defaults"]["rsi_low"] == 40.0
    assert "rsi_low" in tp["params_schema"]["properties"]
    assert tp["profit_lock"] is None
    assert by_name["london_breakout"]["profit_lock"] == {
        "levels": [[1.25, 0.5], [2.0, 1.0]],
        "unit": "R",
        "trail": True,
    }


async def test_strategies_endpoint_lists_each_strategys_live_rules(api) -> None:  # type: ignore[no-untyped-def]
    by_name = {s["name"]: s for s in (await api.get("/api/v1/strategies")).json()}
    assert by_name["ai_scalper"]["strategy_rules"] == {
        "exit_mode": "partial",
        "partial_fraction": 0.5,
        "time_stop_bars": 36,
        "max_consecutive_losses": 2,
        "trail_after_tp1": True,
    }
    # The profit lock is a run setting of its own, not among these rules.
    assert by_name["london_breakout"]["strategy_rules"] == {}


async def run_config(api, config: dict[str, object]) -> dict[str, object]:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "ai_scalper",
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": config,
    }
    res = await api.post("/api/v1/backtests", json=body)
    assert res.status_code == 202, res.text
    stored: dict[str, object] = (await api.get(f"/api/v1/backtests/{res.json()['id']}")).json()[
        "config"
    ]
    return stored


async def test_a_run_takes_the_strategys_rules_for_what_it_leaves_out(api) -> None:  # type: ignore[no-untyped-def]
    config = await run_config(api, {"risk_percent": 0.5})
    assert config["exit_mode"] == "partial" and config["partial_fraction"] == 0.5
    assert config["time_stop_bars"] == 36 and config["max_consecutive_losses"] == 2
    assert config["trail_after_tp1"] is True and config["risk_percent"] == 0.5
    assert config["changed_from_strategy"] == {}


async def test_a_run_applies_every_setting_it_sends(api) -> None:  # type: ignore[no-untyped-def]
    """No setting is refused: the run executes what was sent and records the live value of each
    rule it changed (the page then says the result is not as traded live)."""
    config = await run_config(
        api,
        {
            "exit_mode": "tp2",
            "time_stop_bars": None,
            "max_consecutive_losses": 4,
            "partial_fraction": 0.5,  # sent, but equal to live: not a change
        },
    )
    assert config["exit_mode"] == "tp2"
    assert config["time_stop_bars"] is None and config["max_consecutive_losses"] == 4
    assert config["strategy_rules"]["exit_mode"] == "partial"  # type: ignore[index]
    assert config["changed_from_strategy"] == {
        "exit_mode": "partial",
        "time_stop_bars": 36,
        "max_consecutive_losses": 2,
    }


async def test_the_worker_runs_the_stored_settings(api, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A run that changed a rule is not put back to the strategy's rules by the worker."""
    from app.backtest import runner

    seen: list[tuple[str, bool]] = []
    real = runner.execute

    def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen.append((args[6].exit_mode, args[9]))
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "execute", spy)
    body = {
        "strategy": "trend_pullback",  # the strategy the test data serves
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": {"exit_mode": "tp1"},
    }
    run_id = uuid.UUID((await api.post("/api/v1/backtests", json=body)).json()["id"])
    await execute_run(api.sessions, run_id)
    assert seen == [("tp1", False)]  # tp1 as sent; the strategy's rules are not applied again


@pytest.mark.parametrize(
    ("strategy", "config"),
    [("ai_scalper", {"exit_mode": "trail"}), ("london_breakout", {"signal_exit": True})],
)
async def test_exits_a_strategy_has_no_data_for_are_explained(api, strategy, config) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": strategy,
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": config,
    }
    res = await api.post("/api/v1/backtests", json=body)
    assert res.status_code == 422 and strategy in res.text


@pytest.mark.parametrize(
    ("lock", "expected"),
    [
        ({"profit_lock": "strategy"}, ([[1.25, 0.5], [2.0, 1.0]], "R", True)),
        ({"profit_lock": "off"}, (None, "R", False)),
        (
            {"profit_lock": "pips", "lock_levels": [[50, 0], [100, 50]], "lock_trail": True},
            ([[50, 0], [100, 50]], "pips", True),
        ),
    ],
)
async def test_profit_lock_per_run(api, lock, expected) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "london_breakout",
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": lock,
    }
    res = await api.post("/api/v1/backtests", json=body)
    assert res.status_code == 202, res.text
    config = (await api.get(f"/api/v1/backtests/{res.json()['id']}")).json()["config"]
    assert (config["lock_levels"], config["lock_unit"], config["lock_trail"]) == expected
    assert "profit_lock" not in config and config["intrabar"] is True


@pytest.mark.parametrize(
    "levels",
    [[[100, 100]], [[50, 0], [40, 20]], [[50, 20], [100, 10]], [[1, 0], [2, 1], [3, 2]]],
)
async def test_profit_lock_levels_are_validated(api, levels) -> None:  # type: ignore[no-untyped-def]
    body = {
        "strategy": "london_breakout",
        "start": "2023-05-01T00:00:00Z",
        "end": "2024-02-01T00:00:00Z",
        "config": {"profit_lock": "pips", "lock_levels": levels},
    }
    assert (await api.post("/api/v1/backtests", json=body)).status_code == 422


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
    # A full month, then the shorter one up to the end: both out of sample.
    assert [(w["test_start"], w["test_end"]) for w in detail["windows"]] == [
        ("2024-01-02", "2024-02-02"),
        ("2024-02-02", "2024-02-25"),
    ]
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
