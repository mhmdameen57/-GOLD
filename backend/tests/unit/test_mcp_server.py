"""The Claude MCP server: tools over the same functions as the REST API."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app import mcp_server
from app.data.resample import resample
from app.execution.fake import FakeBroker
from app.execution.service import ExecutionConfig
from app.execution.worker import COMMANDS_KEY, ExecutionWorker
from app.models.market import EconomicEvent
from app.models.signals import Signal
from app.redis_client import get_redis
from app.signals.trades import QUOTE_KEY
from tests.unit.ai.test_ai_trader import _store
from tests.unit.analysis.helpers import random_walk
from tests.unit.api.test_execution_api import add_signal, broker_up, set_mode

TRADING_TOOLS = {
    "execute_signal",
    "place_order",
    "place_pending_order",
    "cancel_pending_order",
    "modify_trade",
    "close_trade",
}


RESEARCH_TOOLS = {"robustness_report"}  # appends to the research log, nothing else


async def test_only_the_trading_tools_can_change_anything() -> None:
    tools = await mcp_server.mcp.list_tools()
    names = {t.name for t in tools}
    assert names >= {"gold_overview", "market_status", "signals", "account", "trades"}
    assert names >= TRADING_TOOLS | RESEARCH_TOOLS
    assert names >= {"run_backtest", "experiments", "selection_report"}
    for tool in tools:
        assert tool.annotations is not None
        trading = tool.name in TRADING_TOOLS
        writes = trading or tool.name in RESEARCH_TOOLS
        assert tool.annotations.read_only_hint is not writes, tool.name
        assert tool.annotations.destructive_hint is trading, tool.name  # the client asks first


async def test_execute_and_close_go_through_the_worker(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    redis = get_redis()
    sid = await add_signal(sessions)
    refused = await mcp_server.execute_signal(str(sid))
    assert (refused["ok"], refused["code"]) == (False, "EXECUTION_DISABLED")

    task = await _running_worker(sessions, redis)
    try:
        opened = await mcp_server.execute_signal(str(sid))
        assert opened["ok"] is True and opened["execution"]["status"] == "open"
        assert opened["execution"]["actor"] == "user:claude-mcp"
        again = await mcp_server.execute_signal(str(sid))
        assert again["code"] == "ALREADY_EXECUTED"  # one signal, one order
        [trade] = (await mcp_server.trades("open"))["items"]
        assert trade["id"] == str(sid)

        # the worker's own checks still decide: price far from this entry
        far = await add_signal(sessions, entry=Decimal("2100"), stop_loss=Decimal("2095"))
        moved = await mcp_server.execute_signal(str(far))
        assert (moved["ok"], moved["code"]) == (False, "PRICE_MOVED")

        moved_stop = await mcp_server.modify_trade(str(sid), stop_loss=1997)
        assert moved_stop["ok"] is True and moved_stop["changed"] == "stop_loss 1995 → 1997"
        wide = await mcp_server.modify_trade(str(sid), stop_loss=1980)
        assert (wide["ok"], wide["code"]) == (False, "STOP_WIDENED")

        closed = await mcp_server.close_trade(str(sid))
        assert closed["ok"] is True and closed["execution"]["status"] == "closed"
    finally:
        task.cancel()


async def test_place_order_opens_a_trade_of_its_own(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    redis = get_redis()
    now = datetime.now(UTC)
    quote = {"bid": 2000.0, "ask": 2000.3, "time": now.timestamp()}
    await redis.set(QUOTE_KEY.format(symbol="XAUUSD"), json.dumps(quote))
    task = await _running_worker(sessions, redis)
    try:
        wrong = await mcp_server.place_order("SELL", 1995, [1990], "stop on the wrong side")
        assert (wrong["ok"], wrong["code"]) == (False, "BAD_STOP")
        thin = await mcp_server.place_order("SELL", 2005, [1999], "target too close")
        assert (thin["ok"], thin["code"]) == (False, "RISK_MIN_RR")
        assert thin["needed"]["single_target"] == 1992.5  # 1.5 × the 5-point stop

        opened = await mcp_server.place_order("SELL", 2005, [1985, 1990], "سبب البيع")
        assert opened["ok"] is True and opened["execution"]["status"] == "open"
        assert (opened["execution"]["tp1"], opened["execution"]["take_profit"]) == (1990, 1985)
        async with sessions() as s:
            signal = await s.get(Signal, uuid.UUID(opened["signal_id"]))
            assert signal is not None
            assert (signal.strategy, signal.explanation) == ("claude_manual", "سبب البيع")
            assert float(signal.risk_reward) == 2.5  # (10 + 15) / 2 over a 5-point stop

            s.add(
                EconomicEvent(
                    source="test",
                    external_id="fomc",
                    time=now + timedelta(minutes=10),
                    country="USD",
                    title="FOMC",
                    impact="high",
                )
            )
            await s.commit()
        news = await mcp_server.place_order("SELL", 2005, [1985], "before the news")
        assert (news["ok"], news["code"]) == (False, "FILTER_NEWS")
    finally:
        task.cancel()


async def test_pending_orders_at_the_broker_and_on_the_platform(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    redis = get_redis()
    quote = {"bid": 2000.0, "ask": 2000.3, "time": datetime.now(UTC).timestamp()}
    await redis.set(QUOTE_KEY.format(symbol="XAUUSD"), json.dumps(quote))
    task = await _running_worker(sessions, redis)
    try:
        above = await mcp_server.place_pending_order("BUY", "LIMIT", 2001, 1996, [2011], "x")
        assert (above["ok"], above["code"]) == (False, "BAD_ENTRY")  # a buy limit goes below
        week = await mcp_server.place_pending_order("BUY", "LIMIT", 1990, 1985, [2000], "x", 200)
        assert week["code"] == "BAD_EXPIRY"

        placed = await mcp_server.place_pending_order(
            "BUY", "LIMIT", 1990, 1985, [2000, 2010], "دعم 1990", expires_in_hours=6
        )
        assert placed["ok"] is True and placed["execution"]["resting"] is True
        assert placed["execution"]["order_kind"] == "LIMIT"
        waiting = await mcp_server.place_pending_order(
            "SELL", "STOP", 1990, 1995, [1975], "كسر 1990", where="platform"
        )
        assert waiting["ok"] is True and waiting["where"] == "platform"

        listed = (await mcp_server.pending_orders())["items"]
        assert {(x["where"], x["entry_type"]) for x in listed} == {
            ("broker", "LIMIT"),
            ("platform", "STOP"),
        }
        async with sessions() as s:
            signal = await s.get(Signal, uuid.UUID(placed["signal_id"]))
            assert signal is not None and signal.outcome == "none"  # no paper simulation

        cancelled = await mcp_server.cancel_pending_order(placed["signal_id"])
        assert cancelled["ok"] is True and cancelled["execution"]["error_code"] == "ORDER_CANCELLED"
        dropped = await mcp_server.cancel_pending_order(waiting["signal_id"])
        assert dropped == {"ok": True, "signal_id": waiting["signal_id"], "status": "cancelled"}
        assert (await mcp_server.pending_orders())["items"] == []
        again = await mcp_server.cancel_pending_order(waiting["signal_id"])
        assert again["code"] == "NOT_PENDING"
    finally:
        task.cancel()


async def _running_worker(sessions, redis) -> asyncio.Task[None]:  # type: ignore[no-untyped-def]
    """The execution worker's command loop on a fake demo broker, in semi_auto mode."""
    await set_mode(sessions, "semi_auto")
    await broker_up(redis, account="1001@Fake-Demo", balance=10_000, equity=10_000)
    worker = ExecutionWorker(sessions, redis, FakeBroker(bid=2000.0, spread=0.3), ExecutionConfig())

    async def work() -> None:
        while True:
            if raw := await redis.lpop(COMMANDS_KEY):
                await worker.handle(json.loads(raw))
            await asyncio.sleep(0.05)

    return asyncio.create_task(work())


async def test_gold_overview_reads_the_platform_data(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m5 = random_walk(288 * 30, seed=7, freq="5min")
    await _store(sessions, m5)
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())

    overview = await mcp_server.gold_overview()
    assert overview["status"]["last_price"] == round(float(resample(m5, "H1")["close"].iloc[-1]), 2)
    assert set(overview["structure"]) == {"H4", "H1", "M15"}
    assert overview["structure"]["H1"]["trend"] in ("up", "down", "sideways")
    assert "rsi14" in overview["indicators_latest"]["H1"]
    assert overview["active_signals"] == []

    page = await mcp_server.candles("H1", 10_000)
    assert len(page["candles"]) == 500 < len(resample(m5, "H1"))  # capped


# --- Research tools ---------------------------------------------------------------------------


async def _store_h1(sessions, bars: int) -> None:  # type: ignore[no-untyped-def]
    from app.data.repository import upsert_candles
    from app.data.types import Candle

    h1 = random_walk(bars, seed=11)
    async with sessions() as s:
        for tf, df in (("H1", h1), ("H4", resample(h1, "H4"))):
            await upsert_candles(
                s,
                "XAUUSD",
                tf,
                [
                    Candle(t.to_pydatetime(), r.open, r.high, r.low, r.close, r.volume)
                    for t, r in df.iterrows()
                ],
            )
        await s.commit()


async def test_run_backtest_reports_the_gate_and_keeps_the_holdout_out(
    sessions, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    await _store_h1(sessions, 24 * 400)
    res = await mcp_server.run_backtest("trend_pullback", "2022-03-01", "2023-01-31")
    assert res["period"] == ["2022-03-01", "2023-01-31"]
    assert res["metrics"]["trades"] > 0 and set(res["gate"]["checks"]) == {
        "profit_factor",
        "max_drawdown_pct",
        "trades",
    }
    assert res["by_year"][0]["year"] == 2022 and len(res["last_trades"]) <= 10
    # An end inside the newest 6 months is moved back before them.
    late = await mcp_server.run_backtest("trend_pullback", "2022-03-01")
    assert late["end_used"] <= mcp_server._holdout_start().date().isoformat()
    wf = await mcp_server.run_backtest(
        "trend_pullback", "2022-01-03", "2023-02-01", walk_forward=True,
        grid={"rsi_low": [35.0, 40.0]}, train_months=6, test_months=3,
    )  # fmt: skip
    assert wf["windows"] and "oos_metrics" in wf
    assert (await mcp_server.run_backtest("nope", "2022-03-01"))["code"] == "UNKNOWN_STRATEGY"
    bad = await mcp_server.run_backtest("trend_pullback", "2022-03-01", params={"typo": 1})
    assert bad["code"] == "BAD_REQUEST"


async def test_robustness_is_logged_as_a_trial_and_never_opens_the_holdout(  # type: ignore[no-untyped-def]
    sessions, monkeypatch, tmp_path
) -> None:
    from app.backtest import robustness

    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    monkeypatch.setattr(robustness, "EXPERIMENT_LOG", tmp_path / "experiments.jsonl")
    final = await mcp_server.robustness_report("trend_pullback", "2022-01-03", "h", final=True)
    assert final["code"] == "FINAL_REFUSED"
    blank = await mcp_server.robustness_report("trend_pullback", "2022-01-03", "  ")
    assert blank["code"] == "NO_HYPOTHESIS"

    await _store_h1(sessions, 24 * 500)
    report = await mcp_server.robustness_report(
        "trend_pullback", "2022-01-03", "pullbacks in a trend resume", "2023-05-01",
        random_runs=10,
    )  # fmt: skip
    assert report["trial"] == 1 and "holdout" not in report
    assert report["development_period"][1] == "2022-11-01"  # 6 months held out
    log = await mcp_server.experiments()
    assert log["trials_by_strategy"] == {"trend_pullback": 1}
    assert log["items"][0]["hypothesis"] == "pullbacks in a trend resume"


async def test_selection_report_tool(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(mcp_server, "_session", lambda: sessions())
    res = await mcp_server.selection_report()
    assert res["reviews"] == 0 and res["selection_edge_r"] is None
    assert (await mcp_server.selection_report(since="not a date"))["code"] == "BAD_DATE"
