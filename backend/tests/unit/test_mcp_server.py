"""The Claude MCP server: read-only tools over the same functions as the REST API."""

from app import mcp_server
from app.data.resample import resample
from tests.unit.ai.test_ai_trader import _store
from tests.unit.analysis.helpers import random_walk


async def test_every_tool_is_read_only() -> None:
    tools = await mcp_server.mcp.list_tools()
    assert {t.name for t in tools} >= {"gold_overview", "market_status", "signals", "strategies"}
    for tool in tools:
        assert tool.annotations is not None and tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name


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
