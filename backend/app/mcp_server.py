"""MCP server: gives Claude the platform's market analysis, signals, account and trades, and
lets it execute an active signal, open a trade or a pending order of its own, or close one.

    uv run --extra mt5 python -m app.mcp_server      # stdio, from backend/

Every tool goes through the same functions as the REST API, so the answers match the web UI.
execute_signal and close_trade are the web UI's Execute / Close buttons:
they queue the same command for the execution worker, which re-runs every check (kill switch,
execution mode, demo-only, price drift, risk and funded-account limits) before sending
anything. place_order turns Claude's own analysis into a `claude_manual` signal (news filter
and minimum reward/risk checked first) and executes it the same way. The trading tools are
marked destructive, so the client asks before each call.

Research tools (run_backtest, robustness_report, experiments, selection_report) make Claude
the research agent: they compute and read, robustness_report appends each run to the
experiment log as a trial, and none of them uses the newest HOLDOUT_MONTHS of data.
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Literal, cast

import structlog
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from app.data.types import Timeframe

# stdout carries the MCP protocol: every log line must go to stderr.
structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
# Sends real orders: the client asks the person before every call.
TRADING = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
# Writes only to the research log (an appended line), never to the market or the account.
RESEARCH = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
HOLDOUT_MONTHS = 6  # the newest data: the final, one-time test of a strategy
MCP_USER = SimpleNamespace(email="claude-mcp")  # audit actor: "user:claude-mcp"
RESULT_WAIT = 15.0  # seconds to wait for the execution worker's answer
MANUAL_STRATEGY = "claude_manual"  # the strategy name of place_order trades
MANUAL_TTL = timedelta(minutes=5)  # a place_order signal is executed now or never
MAX_PENDING_HOURS = 168.0  # a pending order lives at most a week
MAX_CANDLES = 500
STRUCTURE_TFS: tuple[Timeframe, ...] = ("H4", "H1", "M15")

mcp = MCPServer(
    name="gold-platform",
    instructions=(
        "Live XAU/USD analysis from the gold platform (MetaTrader 5 data). Start with "
        "gold_overview for a multi-timeframe picture, then drill down with market_structure, "
        "levels, indicators, candles and economic_events. Signals, performance and strategies "
        "show what the platform's own engine decided and how it did. account and trades show "
        "the account and its positions. execute_signal (an active signal), place_order (a trade "
        "from your own analysis), place_pending_order (a Limit/Stop at the broker or watched "
        "by the platform), cancel_pending_order, modify_trade (move a stop or target) and "
        "close_trade send "
        "real orders through the execution worker and its risk checks: call them only when the "
        "user explicitly asks, after showing what will happen (direction, entry, stop, targets, "
        "account demo/live). When market_status shows data_stale or a data_gap, the candles "
        "behind the analysis are late or incomplete: say so, and do not trade on it until it "
        "clears. All times are UTC. Analysis supports a decision, it "
        "never guarantees a profit — say so when giving a view. Research: run_backtest, "
        "robustness_report (logs every run as a trial, with its hypothesis), experiments (the "
        "log: read it first) and selection_report (does the AI reviewer pick better than the "
        "rule). The newest 6 months are held out from all of them."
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
    next high-impact event, whether ticks are stale (data_stale), the longest hole in the last
    24 h of stored candles (data_gap: from/to/minutes, null when complete) and whether the
    broker is connected."""
    from app.api.v1.market import get_market_status
    from app.redis_client import get_redis

    async with _session() as s:
        return _json(await get_market_status(s, get_redis()))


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
    """Closed results — the broker account's real trades while one is connected, else paper:
    summary (PF, win rate, drawdown, return), monthly, per strategy, and live vs backtest."""
    from app.api.v1.account import get_performance
    from app.redis_client import get_redis

    async with _session() as s:
        res = await get_performance(s, get_redis(), MCP_USER, from_=None, to=None)  # type: ignore[arg-type]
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


# --- Research -----------------------------------------------------------------------------------
# Claude Code as the research agent (review §6.4, phase 1). The last HOLDOUT_MONTHS of data are
# the final test of a strategy, looked at once by a person with `--final`: these tools never
# show them, and robustness_report refuses final=True.


def _holdout_start() -> datetime:
    import pandas as pd

    held = pd.Timestamp.now(tz=UTC).normalize() - pd.DateOffset(months=HOLDOUT_MONTHS)
    return cast(datetime, held.to_pydatetime())


def _period(start: str, end: str | None) -> tuple[datetime, datetime] | dict[str, Any]:
    try:
        s = datetime.fromisoformat(start).replace(tzinfo=UTC)
        e = datetime.fromisoformat(end).replace(tzinfo=UTC) if end else datetime.now(UTC)
    except ValueError as exc:
        return _refuse("BAD_DATE", f"dates are YYYY-MM-DD: {exc}")
    if s >= e:
        return _refuse("BAD_PERIOD", "start must be before end")
    return s, e


async def _research_frames(strategy: str, start: datetime, end: datetime) -> Any:
    from app.backtest.runner import load_frames, warmup_margin
    from app.config import get_settings
    from app.strategies import REGISTRY

    cls = REGISTRY[strategy]
    async with _session() as s:
        return await load_frames(
            s,
            get_settings().symbol,
            (cls.timeframe, *cls.higher_timeframes),
            start,
            end,
            events=cls.needs_events,
            warmup=warmup_margin(cls),
        )


@mcp.tool(annotations=READ_ONLY)
async def run_backtest(
    strategy: str,
    start: str,
    end: str | None = None,
    params: dict[str, Any] | None = None,
    risk_percent: float = 0.5,
    exit_mode: Literal["partial", "tp1", "tp2", "trail"] = "partial",
    walk_forward: bool = False,
    grid: dict[str, list[Any]] | None = None,
    train_months: int = 12,
    test_months: int = 3,
) -> dict[str, Any]:
    """Backtest a strategy on stored candles (dates YYYY-MM-DD, UTC): metrics, the eligibility
    gate (PF > 1.3, maxDD < 15 %, >= 30 trades), results by year, skipped signals and the last
    trades. walk_forward=True optimises `grid` (<= 50 combinations) on train_months and trades
    the next test_months, out of sample only. The strategy's own rules (time stop, daily caps,
    exit mode overrides) apply. The last 6 months of data are held out for the final test and
    are never used: a later `end` is moved back (see `end_used`). Runs take seconds to minutes."""
    from app.backtest.costs import CostModel
    from app.backtest.engine import EngineConfig
    from app.backtest.metrics import compute_metrics, eligibility
    from app.backtest.robustness import by_year
    from app.backtest.runner import execute, lock_config
    from app.backtest.walk_forward import WalkForwardResult
    from app.risk.profit_lock import resolve
    from app.strategies import REGISTRY

    if strategy not in REGISTRY:
        return _refuse("UNKNOWN_STRATEGY", f"one of: {', '.join(sorted(REGISTRY))}")
    period = _period(start, end)
    if isinstance(period, dict):
        return period
    s, e = period
    e = min(e, _holdout_start())
    if s >= e:
        return _refuse("HOLDOUT", f"the period must start before {e.date()} (the held-out data)")
    cls = REGISTRY[strategy]
    config = EngineConfig(
        **{
            "risk_percent": min(max(risk_percent, 0.01), 2.0),
            "exit_mode": exit_mode,
            **cls.engine_overrides,
            **lock_config(resolve("strategy", [], False, cls)),
        }
    )
    frames = await _research_frames(strategy, s, e)
    mode = "walk_forward" if walk_forward else "single"
    wf_grid = {"values": grid or {}, "train_months": train_months, "test_months": test_months}
    try:
        result = await asyncio.to_thread(
            execute, strategy, params or {}, frames, s, e, CostModel(), config, mode, wf_grid
        )
    except ValueError as exc:  # bad parameters, a grid over the cap, no candles
        return _refuse("BAD_REQUEST", str(exc))
    out: dict[str, Any] = {
        "strategy": strategy,
        "period": [s.date().isoformat(), e.date().isoformat()],
        "end_used": e.date().isoformat(),
        "config": config.to_dict(),
    }
    if isinstance(result, WalkForwardResult):
        m = result.oos_metrics
        out |= {
            "windows": [
                {
                    "test": [w.test_start, w.test_end],
                    "params": w.params,
                    "trades": w.test_metrics["trades"],
                    "profit_factor": w.test_metrics["profit_factor"],
                    "net_profit": w.test_metrics["net_profit"],
                }
                for w in result.windows
            ],
            "oos_metrics": m.to_dict(),
            "by_year": by_year(result.oos_trades, config.initial_balance),
        }
    else:
        m = compute_metrics(result.trades, result.equity, result.initial_balance, result.marked)
        out |= {
            "metrics": m.to_dict(),
            "signals": result.signals,
            "skipped": result.skipped,
            "by_year": by_year(result.trades, config.initial_balance),
            "last_trades": [t.to_dict() for t in result.trades[-10:]],
        }
    out["gate"] = eligibility(m.to_dict())
    return _json(out)


@mcp.tool(annotations=RESEARCH)
async def robustness_report(
    strategy: str,
    start: str,
    hypothesis: str,
    end: str | None = None,
    params: dict[str, Any] | None = None,
    risk_percent: float = 0.5,
    random_runs: int = 100,
    final: bool = False,
) -> dict[str, Any]:
    """Is a result an edge or luck? Trades, results by year, a parameter plateau, doubled
    costs, Monte Carlo drawdown and a random-direction test, each with its pass mark, and
    `robust` when all pass. The last 6 months of [start, end] are held out and not evaluated.
    `hypothesis` (one line: why it should work) is required: every run is appended to
    docs/research/experiments.jsonl and `trial` says how many runs this strategy has had —
    the more trials, the more a good result may be luck. final=True (the held-out months) is
    refused: that look is for a person, once, with the CLI. Takes minutes."""
    from app.backtest import robustness
    from app.backtest.engine import EngineConfig
    from app.backtest.robustness import analyze, log_experiment
    from app.strategies import REGISTRY

    if final:
        return _refuse(
            "FINAL_REFUSED",
            "the holdout is evaluated once, by a person: python -m app.backtest.robustness "
            "... --final",
        )
    if strategy not in REGISTRY:
        return _refuse("UNKNOWN_STRATEGY", f"one of: {', '.join(sorted(REGISTRY))}")
    if not hypothesis.strip():
        return _refuse("NO_HYPOTHESIS", "say in one line why it should work")
    period = _period(start, end)
    if isinstance(period, dict):
        return period
    s, e = period
    e = min(e, datetime.now(UTC))
    frames = await _research_frames(strategy, s, e)
    try:
        report = await asyncio.to_thread(
            analyze,
            strategy,
            params or {},
            frames,
            s,
            e,
            holdout_months=HOLDOUT_MONTHS,
            final=False,
            config=EngineConfig(risk_percent=min(max(risk_percent, 0.01), 2.0)),
            random_runs=min(max(random_runs, 10), 200),
        )
    except ValueError as exc:
        return _refuse("BAD_REQUEST", str(exc))
    report["trial"] = await asyncio.to_thread(
        log_experiment, report, hypothesis.strip(), robustness.EXPERIMENT_LOG
    )
    report.pop("plateau", None)  # one row per neighbour; plateau_share and the check stay
    return _json(report)


@mcp.tool(annotations=READ_ONLY)
async def experiments(strategy: str | None = None, limit: int = 30) -> dict[str, Any]:
    """The research log (docs/research/experiments.jsonl): every robustness run with its
    hypothesis, parameters, summary, checks and trial number, newest first, plus the number of
    trials per strategy. Read it before proposing a new variant: many trials on one strategy
    lower the trust in its best result."""
    from collections import Counter

    from app.backtest.robustness import EXPERIMENT_LOG

    entries: list[dict[str, Any]] = []
    if EXPERIMENT_LOG.exists():
        text = await asyncio.to_thread(EXPERIMENT_LOG.read_text, encoding="utf-8")
        entries = [json.loads(line) for line in text.splitlines() if line.strip()]
    trials = Counter(x.get("strategy") for x in entries)
    if strategy:
        entries = [x for x in entries if x.get("strategy") == strategy]
    return _json(
        {
            "trials_by_strategy": dict(trials),
            "items": entries[::-1][: min(max(limit, 1), 200)],
        }
    )


@mcp.tool(annotations=READ_ONLY)
async def selection_report(
    strategy: str = "ai_scalper", since: str | None = None
) -> dict[str, Any]:
    """Does the AI reviewer pick better trades than the rule alone? For every reviewed proposal
    (entered, skipped, unavailable), the result of the rule's own levels, grouped by the model's
    decision; selection_edge_r = average R of entered minus skipped. Near zero means the model
    adds nothing to the choice (docs/research/ai-scalper.md). `since`: YYYY-MM-DD."""
    from app.ai.reviews import selection_report as report

    after = None
    if since:
        try:
            after = datetime.fromisoformat(since).replace(tzinfo=UTC)
        except ValueError as exc:
            return _refuse("BAD_DATE", str(exc))
    async with _session() as s:
        return _json(await report(s, strategy, after))


# --- Account and trading ------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def account() -> dict[str, Any]:
    """The account (the broker's while the execution worker is connected, otherwise paper):
    balance, equity, daily/weekly loss headroom, open positions; plus the execution mode
    (signals_only / semi_auto / auto) and whether the broker is ready to trade, demo or live."""
    from app.api.v1.account import get_account
    from app.api.v1.execution import get_execution_status
    from app.redis_client import get_redis

    async with _session() as s:
        acc = await get_account(s, get_redis(), MCP_USER)  # type: ignore[arg-type]
        execution = await get_execution_status(s, get_redis(), MCP_USER)  # type: ignore[arg-type]
    broker = execution["broker"]
    broker.pop("external", None)  # list_trades shows positions
    return _json(acc | {"execution_mode": execution["mode"], "broker": broker})


@mcp.tool(annotations=READ_ONLY)
async def trades(
    state: Literal["open", "closed"] | None = "open", limit: int = 20
) -> dict[str, Any]:
    """Trades on the account (broker positions while connected, otherwise paper), newest first.
    Each item's `id` is what close_trade takes. limit ≤ 200."""
    from app.api.v1.account import list_trades
    from app.redis_client import get_redis

    async with _session() as s:
        res = await list_trades(
            s,
            get_redis(),
            MCP_USER,  # type: ignore[arg-type]
            state=state,
            limit=min(max(limit, 1), 200),
            offset=0,
        )
    return _json(res)


@mcp.tool(annotations=TRADING)
async def execute_signal(signal_id: str) -> dict[str, Any]:
    """REAL ORDER. Execute an active signal at the broker, exactly like the web UI's Execute
    button. The execution worker re-checks the kill switch, the execution mode, demo-only, price
    drift, the risk and funded-account limits, and sizes the lot itself; any refusal comes back
    with its code. A signal executes at most once."""
    from sqlalchemy import func, select

    from app.api.v1.execution import execute_signal as queue_execute
    from app.core.errors import AppError
    from app.models.audit import AuditLog
    from app.redis_client import get_redis

    sid = uuid.UUID(signal_id)
    async with _session() as s:
        last_audit = await s.scalar(select(func.max(AuditLog.id))) or 0
        try:
            res = await queue_execute(sid, s, get_redis(), MCP_USER)  # type: ignore[arg-type]
        except AppError as exc:
            return _json({"ok": False, "code": exc.code, "message": exc.message})
    if not res["queued"]:  # executed before: the same signal never opens twice
        return _json({"ok": False, "code": "ALREADY_EXECUTED", "execution": res["execution"]})
    return _json(
        await _wait(lambda: _execution_result(sid, last_audit))
        or {
            "ok": None,
            "message": "queued; the execution worker has not answered yet, check trades",
        }
    )


@mcp.tool(annotations=TRADING)
async def place_order(
    direction: Literal["BUY", "SELL"],
    stop_loss: float,
    take_profits: list[float],
    reason: str,
) -> dict[str, Any]:
    """REAL ORDER. Open a market trade from your own analysis (strategy `claude_manual`).

    One or two targets; with two, the platform closes half at the first. The stop must be on the
    losing side of the current price and every target on the winning side. Refused near
    high-impact news (the engine's news filter) and when the reward/risk (average of the targets)
    is below the engine's min_risk_reward. The order then goes through execute_signal: the
    worker's checks decide and it sizes the lot at the configured risk percent. `reason` (the
    analysis behind the trade, in the user's language) is stored with the trade."""
    from app.signals.config import load_settings
    from app.signals.engine import _news
    from app.signals.filters import news_filter

    now = datetime.now(UTC)
    quote = await _quote(now)
    if quote is None:
        return _refuse("NO_PRICE", "no live quote")
    entry = float(quote["ask"] if direction == "BUY" else quote["bid"])
    plan = _plan(direction, entry, stop_loss, take_profits)
    if isinstance(plan, dict):
        return plan
    targets, rr = plan

    async with _session() as s:
        settings = await load_settings(s)
        hit = news_filter(
            await _news(s, now, settings.news_filter_minutes),
            now,
            settings.news_filter_minutes,
            [c.strip() for c in settings.news_countries.split(",") if c.strip()],
        )
        if hit:
            event = hit[1]
            return _refuse("FILTER_NEWS", f"{event.title} at {event.time.isoformat()}")
        if rr < float(settings.min_risk_reward):
            return _min_rr_refusal(
                direction, entry, stop_loss, targets, rr, float(settings.min_risk_reward)
            )
        sid = await _manual_signal(
            s, direction, entry, stop_loss, targets, rr, reason, now, now + MANUAL_TTL
        )
    return await _execute_or_cancel(sid)


@mcp.tool(annotations=TRADING)
async def place_pending_order(
    direction: Literal["BUY", "SELL"],
    order_type: Literal["LIMIT", "STOP"],
    entry: float,
    stop_loss: float,
    take_profits: list[float],
    reason: str,
    expires_in_hours: float = 24.0,
    where: Literal["broker", "platform"] = "broker",
) -> dict[str, Any]:
    """REAL ORDER. A Buy/Sell Limit or Stop at `entry` from your own analysis (`claude_manual`).

    LIMIT buys below / sells above the current price, STOP buys above / sells below it; refused
    if the price is already there. Targets and the minimum reward/risk as in place_order, judged
    from `entry`. Expires after `expires_in_hours` (0.25 to 168).

    where="broker": a real pending order at the broker with its stop and targets. It fills even
    while the platform's computer sleeps. Every check (risk, funded-account limits counting the
    other resting orders, kill switch) runs now and the lot is sized now; the platform removes
    it at its expiry, on the kill switch and on a funded-account breach while it is running.
    where="platform": nothing is sent now. The platform watches the price and executes at market
    when it touches `entry`, running every check again at that moment; a gap beyond the
    allowed drift refuses it. It never fills while the platform is down.

    The news filter does not apply (the fill time is unknown). Cancel with cancel_pending_order;
    pending_orders lists them."""
    from app.execution.base import touched
    from app.redis_client import get_redis
    from app.risk.kill_switch import get_state
    from app.signals.config import load_settings

    now = datetime.now(UTC)
    if not 0.25 <= expires_in_hours <= MAX_PENDING_HOURS:
        return _refuse("BAD_EXPIRY", f"expires_in_hours must be 0.25 to {MAX_PENDING_HOURS}")
    quote = await _quote(now)
    if quote is None:
        return _refuse("NO_PRICE", "no live quote")
    bid, ask = float(quote["bid"]), float(quote["ask"])
    if touched(direction, order_type, bid, ask, entry):
        side = "below" if (direction == "BUY") == (order_type == "LIMIT") else "above"
        price = ask if direction == "BUY" else bid
        return _refuse(
            "BAD_ENTRY", f"a {direction} {order_type} must be {side} the current price {price}"
        )
    plan = _plan(direction, entry, stop_loss, take_profits)
    if isinstance(plan, dict):
        return plan
    targets, rr = plan

    async with _session() as s:
        settings = await load_settings(s)
        if rr < float(settings.min_risk_reward):
            return _min_rr_refusal(
                direction, entry, stop_loss, targets, rr, float(settings.min_risk_reward)
            )
        if where == "platform":  # fail now rather than when the price gets there
            if settings.execution_mode == "signals_only":
                return _refuse("EXECUTION_DISABLED", "execution mode is signals only")
            if (await get_state(get_redis(), s)).active:
                return _refuse("KILL_SWITCH", "kill switch is on")
        sid = await _manual_signal(
            s,
            direction,
            entry,
            stop_loss,
            targets,
            rr,
            reason,
            now,
            now + timedelta(hours=expires_in_hours),
            entry_type=order_type,
            trigger=where,
        )
    if where == "broker":
        return await _execute_or_cancel(sid)
    return {
        "ok": True,
        "signal_id": str(sid),
        "where": "platform",
        "message": "waiting for the price; executed at market when it touches the entry, "
        "while the execution worker runs",
        "expires_at": (now + timedelta(hours=expires_in_hours)).isoformat(),
    }


@mcp.tool(annotations=TRADING)
async def modify_trade(
    trade_id: str,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    tp1: float | None = None,
) -> dict[str, Any]:
    """REAL ORDER CHANGE. Move the stop and/or targets of an open trade (`trade_id` = the `id`
    from trades); leave out what stays.

    The stop must stay on the losing side of the current price and may not go beyond the
    original stop (the lot was sized on it) — moving it to break-even or into profit is fine.
    `take_profit` is the final target at the broker; `tp1` the first target where the platform
    closes half and moves the stop to break-even (only before it is reached). The execution
    worker checks and sends it; a refusal comes back with its code and the reason."""
    from sqlalchemy import func, select

    from app.api.v1.execution import queue_command
    from app.models.audit import AuditLog
    from app.models.execution import Execution
    from app.redis_client import get_redis

    sid = uuid.UUID(trade_id)
    async with _session() as s:
        e = await s.scalar(
            select(Execution).where(
                Execution.signal_id == sid, Execution.status.in_(("open", "partial"))
            )
        )
        if e is None:
            return _refuse("NOT_OPEN", "no open trade with this id at the broker")
        last_audit = await s.scalar(select(func.max(AuditLog.id))) or 0
        levels = {"stop_loss": stop_loss, "take_profit": take_profit, "tp1": tp1}
        await queue_command(
            get_redis(),
            {"op": "modify", "execution_id": str(e.id), "actor": f"user:{MCP_USER.email}"}
            | {k: v for k, v in levels.items() if v is not None},
        )

    async def answer() -> dict[str, Any] | None:
        from app.execution.service import execution_to_dict

        async with _session() as s:
            row = await s.scalar(
                select(AuditLog)
                .where(
                    AuditLog.entity_id == str(sid),
                    AuditLog.action.in_(("execution.modified", "execution.modify_refused")),
                    AuditLog.id > last_audit,
                )
                .limit(1)
            )
            if row is None:
                return None
            message = (row.payload or {}).get("message")
            if row.action == "execution.modify_refused":
                return _refuse(row.reason or "REFUSED", message or "")
            fresh = await s.get(Execution, e.id)
        return {"ok": True, "changed": message, "execution": execution_to_dict(fresh)}

    return _json(
        await _wait(answer)
        or {"ok": None, "message": "sent; the execution worker has not answered yet"}
    )


@mcp.tool(annotations=TRADING)
async def cancel_pending_order(signal_id: str) -> dict[str, Any]:
    """Cancel a pending order from place_pending_order that has not filled yet. `signal_id` is
    the id place_pending_order (or pending_orders) returned."""
    from app.api.v1.execution import queue_command
    from app.core.audit import audit
    from app.core.events import publish
    from app.execution.pending import is_resting, trigger_of
    from app.models.signals import Signal
    from app.redis_client import get_redis
    from app.signals.serialize import signal_to_dict

    sid = uuid.UUID(signal_id)
    async with _session() as s:
        signal = await s.get(Signal, sid)
        if signal is None:
            return _refuse("NOT_FOUND", "unknown signal")
        if signal.status == "active" and trigger_of(signal) == "platform":
            signal.status, signal.reject_reason = "cancelled", "CANCELLED"
            await audit(
                s,
                actor=f"user:{MCP_USER.email}",
                action="signal.cancelled",
                entity="signal",
                entity_id=signal_id,
            )
            await s.commit()
            await s.refresh(signal)
            await publish(get_redis(), "signals", "signal.updated", signal_to_dict(signal))
            return {"ok": True, "signal_id": signal_id, "status": "cancelled"}
        e = await _execution_of(s, sid)
        if e is None or not is_resting(e):
            return _refuse("NOT_PENDING", f"nothing waiting: the signal is {signal.status}")
        await queue_command(
            get_redis(),
            {"op": "cancel", "execution_id": str(e.id), "actor": f"user:{MCP_USER.email}"},
        )
    return _json(
        await _wait(lambda: _order_settled(sid))
        or {"ok": None, "message": "cancel sent; the worker has not confirmed yet"}
    )


@mcp.tool(annotations=READ_ONLY)
async def pending_orders() -> dict[str, Any]:
    """Pending orders from place_pending_order that have not filled: resting at the broker
    (ticket, lots sized at placement) or waiting on the platform."""
    from sqlalchemy import select

    from app.execution.pending import is_resting, trigger_of
    from app.execution.service import execution_to_dict
    from app.models.execution import Execution
    from app.models.signals import Signal
    from app.signals.serialize import signal_to_dict

    async with _session() as s:
        waiting = (
            await s.scalars(
                select(Signal).where(
                    Signal.status == "active", Signal.entry_type.in_(("LIMIT", "STOP"))
                )
            )
        ).all()
        resting = [
            e
            for e in (await s.scalars(select(Execution).where(Execution.status == "pending"))).all()
            if is_resting(e)
        ]
        signals = {e.signal_id: await s.get(Signal, e.signal_id) for e in resting}
    items = [
        {"where": "platform", **_pending_view(signal_to_dict(x))}
        for x in waiting
        if trigger_of(x) == "platform"
    ] + [
        {
            "where": "broker",
            **_pending_view(signal_to_dict(signals[e.signal_id])),
            "execution": execution_to_dict(e),
        }
        for e in resting
        if signals[e.signal_id] is not None
    ]
    return _json({"items": items})


def _pending_view(signal: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "direction", "entry_type", "entry", "stop_loss", "take_profits", "valid_until")
    return {k: signal.get(k) for k in keys} | {"explanation": signal.get("explanation")}


def _refuse(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _min_rr_refusal(
    direction: str, entry: float, stop_loss: float, targets: list[float], rr: float, min_rr: float
) -> dict[str, Any]:
    """RISK_MIN_RR with the levels that would pass: a single target, the final target with TP1
    kept, or the stop for these targets."""
    sign = 1 if direction == "BUY" else -1
    need = abs(entry - stop_loss) * min_rr  # the average target distance required
    reward = sum(abs(t - entry) for t in targets) / len(targets)
    needed: dict[str, float] = {
        "single_target": round(entry + sign * need, 2),
        "stop_for_these_targets": round(entry - sign * reward / min_rr, 2),
    }
    if len(targets) == 2:
        needed["final_target_keeping_tp1"] = round(
            entry + sign * (2 * need - abs(targets[0] - entry)), 2
        )
    beyond = "above" if sign > 0 else "below"
    message = (
        f"reward/risk {rr:.2f} < {min_rr}: from {entry} with the stop at {stop_loss} the "
        f"targets must average {need:.2f} away. One target at {needed['single_target']} or "
        f"{beyond}"
    )
    if "final_target_keeping_tp1" in needed:
        message += (
            f", or keep TP1 {targets[0]} and move the final target to "
            f"{needed['final_target_keeping_tp1']} or {beyond}"
        )
    message += f", or bring the stop to {needed['stop_for_these_targets']} or closer"
    return _refuse("RISK_MIN_RR", message) | {"needed": needed}


async def _quote(now: datetime) -> dict[str, Any] | None:
    from app.config import get_settings
    from app.redis_client import get_redis
    from app.signals.trades import latest_quote

    return await latest_quote(get_redis(), get_settings().symbol, now)


def _plan(
    direction: str, entry: float, stop_loss: float, take_profits: list[float]
) -> tuple[list[float], float] | dict[str, Any]:
    """The targets nearest first and the reward/risk (average of the targets) from `entry`, or
    a refusal."""
    buy = direction == "BUY"
    sign = 1 if buy else -1
    risk = sign * (entry - stop_loss)
    targets = sorted(take_profits, key=lambda t: sign * (t - entry))
    if not 1 <= len(targets) <= 2:
        return _refuse("BAD_TARGETS", "give one or two take profits")
    if risk <= 0:
        return _refuse("BAD_STOP", f"the stop must be {'below' if buy else 'above'} {entry}")
    if any(sign * (t - entry) <= 0 for t in targets):
        return _refuse("BAD_TARGETS", f"targets must be {'above' if buy else 'below'} {entry}")
    return targets, sum(sign * (t - entry) for t in targets) / len(targets) / risk


async def _manual_signal(
    s: Any,
    direction: str,
    entry: float,
    stop_loss: float,
    targets: list[float],
    rr: float,
    reason: str,
    now: datetime,
    valid_until: datetime,
    *,
    entry_type: str = "MARKET",
    trigger: str | None = None,
) -> uuid.UUID:
    """An active `claude_manual` signal from Claude's analysis (committed); its id."""
    from app.config import get_settings
    from app.core.audit import audit
    from app.execution.pending import pending_reason
    from app.models.signals import Signal

    reasons: list[dict[str, Any]] = [{"code": "manual", "params": {"by": "claude-mcp"}}]
    if trigger is not None:
        reasons.append(pending_reason(entry_type, trigger))  # type: ignore[arg-type]
    signal = Signal(
        symbol=get_settings().symbol,
        timeframe="M15",
        candle_time=now,
        direction=direction,
        entry_type=entry_type,
        entry=Decimal(str(entry)),
        stop_loss=Decimal(str(stop_loss)),
        take_profits={"values": targets},
        risk_reward=Decimal(str(round(rr, 2))),
        confidence=Decimal("0.5"),
        strategy=MANUAL_STRATEGY,
        votes={
            "items": [
                {
                    "strategy": MANUAL_STRATEGY,
                    "direction": direction,
                    "confidence": 0.5,
                    "weight": 1.0,
                }
            ]
        },
        reasons={"items": reasons},
        explanation=reason,
        status="active",
        valid_until=valid_until,
        # The paper model enters at once: it would track a pending order that never filled.
        outcome="pending" if entry_type == "MARKET" else "none",
    )
    s.add(signal)
    await s.flush()
    await audit(
        s,
        actor=f"user:{MCP_USER.email}",
        action="signal.created_manually",
        entity="signal",
        entity_id=str(signal.id),
        payload={
            "entry": entry,
            "entry_type": entry_type,
            "trigger": trigger,
            "stop_loss": stop_loss,
            "take_profits": targets,
            "valid_until": valid_until.isoformat(),
        },
    )
    await s.commit()
    return signal.id


async def _execute_or_cancel(sid: uuid.UUID) -> dict[str, Any]:
    from app.models.signals import Signal

    result = await execute_signal(str(sid))
    if result.get("ok") is False:  # never left for the worker to pick up later
        async with _session() as s:
            signal = await s.get(Signal, sid)
            if signal is not None and signal.status == "active":
                signal.status, signal.reject_reason = "cancelled", result.get("code")
                await s.commit()
    return result | {"signal_id": str(sid)}


async def _execution_of(s: Any, signal_id: uuid.UUID) -> Any:
    from sqlalchemy import select

    from app.models.execution import Execution

    return await s.scalar(select(Execution).where(Execution.signal_id == signal_id))


async def _order_settled(signal_id: uuid.UUID) -> dict[str, Any] | None:
    """A cancel's answer: the order no longer rests (removed, or filled just before)."""
    from app.execution.pending import is_resting
    from app.execution.service import execution_to_dict

    async with _session() as s:
        e = await _execution_of(s, signal_id)
    if e is None or is_resting(e):
        return None
    return {"ok": e.status == "failed", "execution": execution_to_dict(e)}


@mcp.tool(annotations=TRADING)
async def close_trade(trade_id: str) -> dict[str, Any]:
    """REAL ORDER. Close a trade at market, exactly like the web UI's Close button. `trade_id` is
    the `id` from trades (the signal id)."""
    from app.api.v1.account import close_trade as request_close
    from app.core.errors import AppError
    from app.redis_client import get_redis

    tid = uuid.UUID(trade_id)
    async with _session() as s:
        try:
            res = await request_close(tid, s, get_redis(), MCP_USER)  # type: ignore[arg-type]
        except AppError as exc:
            return _json({"ok": False, "code": exc.code, "message": exc.message})
    if not res.get("close_requested"):  # a paper trade closes at once
        return _json({"ok": True, "trade": res})
    return _json(
        await _wait(lambda: _closed_execution(tid))
        or {
            "ok": None,
            "message": "close sent; the broker has not confirmed yet, check trades",
            "trade": res,
        }
    )


async def _wait(check: Any) -> dict[str, Any] | None:
    """Poll `check()` until it returns a result or RESULT_WAIT runs out."""
    deadline = asyncio.get_running_loop().time() + RESULT_WAIT
    while True:
        if (found := await check()) is not None:
            return cast(dict[str, Any], found)
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(0.5)


async def _execution_result(signal_id: uuid.UUID, after_audit: int) -> dict[str, Any] | None:
    """The worker's answer: the execution once it left `pending`, or its refusal."""
    from sqlalchemy import select

    from app.execution.pending import is_resting
    from app.execution.service import execution_to_dict
    from app.models.audit import AuditLog
    from app.models.execution import Execution

    async with _session() as s:
        e = await s.scalar(select(Execution).where(Execution.signal_id == signal_id))
        if e is not None and (e.status != "pending" or is_resting(e)):
            return {"ok": e.status != "failed", "execution": execution_to_dict(e)}
        refused = await s.scalar(
            select(AuditLog)
            .where(
                AuditLog.entity_id == str(signal_id),
                AuditLog.action == "execution.refused",
                AuditLog.id > after_audit,
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
    if refused is None:
        return None
    return {"ok": False, "code": refused.reason, "message": (refused.payload or {}).get("message")}


async def _closed_execution(signal_id: uuid.UUID) -> dict[str, Any] | None:
    from sqlalchemy import select

    from app.execution.service import execution_to_dict
    from app.models.execution import Execution

    async with _session() as s:
        e = await s.scalar(
            select(Execution).where(Execution.signal_id == signal_id, Execution.status == "closed")
        )
    return {"ok": True, "execution": execution_to_dict(e)} if e is not None else None


def _cap(limit: int) -> int:
    return min(max(limit, 1), MAX_CANDLES)


if __name__ == "__main__":
    mcp.run("stdio")
