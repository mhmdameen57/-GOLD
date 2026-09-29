"""Read-only MCP server: gives Claude the platform's market analysis, signals and performance.

    uv run --extra mt5 python -m app.mcp_server      # stdio, from backend/

Every tool reads the database / Redis through the same functions as the REST API, so the
answers match the web UI. There is no tool that places, changes or closes anything: trading
stays behind the web UI, its confirmations and the kill switch.
"""

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import structlog
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from app.data.types import Timeframe

# stdout carries the MCP protocol: every log line must go to stderr.
structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
MAX_CANDLES = 500
STRUCTURE_TFS: tuple[Timeframe, ...] = ("H4", "H1", "M15")

mcp = MCPServer(
    name="gold-platform",
    instructions=(
        "Live XAU/USD analysis from the gold platform (MetaTrader 5 data). Start with "
        "gold_overview for a multi-timeframe picture, then drill down with market_structure, "
        "levels, indicators, candles and economic_events. Signals, performance and strategies "
        "show what the platform's own engine decided and how it did. All times are UTC. "
        "Read-only: nothing here can place or close a trade. Analysis supports a decision, it "
        "never guarantees a profit — say so when giving a view."
    ),
)


def _json[T](value: T) -> T:
    """Plain JSON (datetimes, Decimals, numpy scalars → strings/numbers), same shape."""
    return cast(T, json.loads(json.dumps(value, default=str)))


def _session() -> Any:
    from app.db import get_sessionmaker

    return get_sessionmaker()()


# --- Market -------------------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def market_status() -> dict[str, Any]:
    """Price, session, trend on D1/H4/H1, volatility, spread, macro score, news sentiment, the
    next high-impact event, and whether price data is stale."""
    from app.api.v1.market import get_market_status

    async with _session() as s:
        return _json(await get_market_status(s))


@mcp.tool(annotations=READ_ONLY)
async def candles(timeframe: Timeframe = "H1", limit: int = 100) -> dict[str, Any]:
    """The newest OHLC candles (oldest first, time in UNIX seconds UTC). limit ≤ 500."""
    from app.api.v1.market import get_candles

    async with _session() as s:
        res = await get_candles(
            s, tf=timeframe, to=None, from_=None, limit=_cap(limit), symbol=None
        )
    return _json(res.model_dump(mode="json"))


@mcp.tool(annotations=READ_ONLY)
async def indicators(timeframe: Timeframe = "H1", limit: int = 20) -> dict[str, Any]:
    """Indicator values for the newest candles (EMAs, RSI, ATR, …): columns + rows."""
    from app.api.v1.market import get_indicators

    async with _session() as s:
        res = await get_indicators(s, tf=timeframe, to=None, limit=min(_cap(limit), 200))
    return _json(res.model_dump(mode="json"))


@mcp.tool(annotations=READ_ONLY)
async def market_structure(timeframe: Timeframe = "H1", swing_atr: float = 1.5) -> dict[str, Any]:
    """Trend state, swing points labelled HH/HL/LH/LL, and support/resistance zones with their
    touch counts, nearest to price first."""
    from app.api.v1.market import get_structure

    async with _session() as s:
        return _json(await get_structure(s, tf=timeframe, swing_atr=min(max(swing_atr, 0.5), 5)))


@mcp.tool(annotations=READ_ONLY)
async def levels(timeframe: Timeframe = "H4") -> dict[str, Any]:
    """Horizontal support/resistance levels with touches, plus daily and weekly pivot points."""
    from app.api.v1.market import get_levels

    async with _session() as s:
        res = await get_levels(s, tf=timeframe)
    return _json(res.model_dump(mode="json"))


@mcp.tool(annotations=READ_ONLY)
async def economic_events(
    days_ahead: int = 7, impact: Literal["low", "medium", "high"] | None = "high"
) -> dict[str, Any]:
    """Economic calendar from yesterday to `days_ahead` days ahead (actual/forecast/previous)."""
    from app.api.v1.market import get_events

    now = datetime.now(UTC)
    async with _session() as s:
        res = await get_events(
            s,
            from_=now - timedelta(days=1),
            to=now + timedelta(days=min(max(days_ahead, 0), 30)),
            impact=impact,
            country=None,
        )
    return _json(res.model_dump(mode="json"))


@mcp.tool(annotations=READ_ONLY)
async def gold_overview() -> dict[str, Any]:
    """One call for a full picture: market status, structure on H4/H1/M15 (trend, last swings,
    nearest zones), H4 levels and pivots, the latest H1 and M15 indicators, high-impact events
    in the next 48 h, and the platform's active signals."""
    status = await market_status()
    structure: dict[str, Any] = {}
    for tf in STRUCTURE_TFS:
        snap = await market_structure(tf)
        structure[tf] = {
            "trend": snap.get("trend"),
            "last_swings": snap.get("swings", [])[-6:],
            "nearest_zones": snap.get("zones", [])[:4],
        }
    latest: dict[str, Any] = {}
    for tf in ("H1", "M15"):
        ind = await indicators(tf, 1)
        rows = ind.get("rows") or []
        latest[tf] = dict(zip(ind["columns"], rows[-1], strict=True)) if rows else None
    lv = await levels("H4")
    return {
        "status": status,
        "structure": structure,
        "indicators_latest": latest,
        "levels_h4": {"levels": lv["levels"][:8], "pivots": lv["pivots"]},
        "events_48h": (await economic_events(2, "high"))["items"],
        "active_signals": (await signals("active", 10))["items"],
    }


# --- The platform's own decisions ---------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def signals(status: str | None = None, limit: int = 20) -> dict[str, Any]:
    """The newest signals, optionally filtered by status (comma-separated: candidate, rejected,
    active, expired, cancelled, executed, failed, open, partially_closed, closed). limit ≤ 200."""
    from app.api.v1.signals import list_signals

    async with _session() as s:
        res = await list_signals(
            s,
            status=status,
            strategy=None,
            direction=None,
            from_=None,
            to=None,
            limit=min(max(limit, 1), 200),
            offset=0,
        )
    return _json(res)


@mcp.tool(annotations=READ_ONLY)
async def signal_detail(signal_id: str) -> dict[str, Any]:
    """One signal with its reasons, the AI explanation and its full decision/audit trail."""
    from app.api.v1.signals import get_signal

    async with _session() as s:
        return _json(await get_signal(uuid.UUID(signal_id), s))


@mcp.tool(annotations=READ_ONLY)
async def performance() -> dict[str, Any]:
    """Closed paper results: summary (PF, win rate, drawdown, return), monthly, per strategy,
    and live vs backtest comparison."""
    from app.api.v1.account import get_performance

    async with _session() as s:
        res = await get_performance(s, from_=None, to=None)
    res.pop("equity", None)  # the curve is long; the summary carries its drawdown
    return _json(res)


@mcp.tool(annotations=READ_ONLY)
async def strategies() -> list[dict[str, Any]]:
    """Each strategy: enabled, weight, parameters, why it is disabled, and whether it is
    eligible for automatic execution (backtest gate / live track record / health)."""
    from app.execution.modes import strategy_eligibility
    from app.redis_client import get_redis
    from app.signals.config import load_configs

    out = []
    async with _session() as s:
        for name, cfg in sorted((await load_configs(s)).items()):
            elig = await strategy_eligibility(s, get_redis(), cfg)
            out.append(
                {
                    "name": name,
                    "enabled": cfg.enabled,
                    "weight": cfg.weight,
                    "params": cfg.params,
                    "disabled_reason": cfg.disabled_reason,
                    "eligible": elig["eligible"],
                    "demo_only": elig["demo_only"],
                    "failed": [c["key"] for c in elig["criteria"] if not c["ok"]],
                }
            )
    return _json(out)


def _cap(limit: int) -> int:
    return min(max(limit, 1), MAX_CANDLES)


if __name__ == "__main__":
    mcp.run("stdio")
