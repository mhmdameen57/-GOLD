"""Load candles from the database, run a backtest or walk-forward, and store the result."""

import asyncio
import traceback
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig, run_backtest
from app.backtest.metrics import compute_metrics
from app.backtest.walk_forward import WalkForwardResult, walk_forward
from app.data.repository import load_candles
from app.data.resample import candles_to_frame, resample
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.backtest import BacktestRun
from app.models.market import CandleRow
from app.risk.profit_lock import ProfitLock
from app.strategies import REGISTRY
from app.strategies.base import Strategy

log = structlog.get_logger()

# History loaded before `start` so indicators (EMA200 on H4 ≈ 34 days) are warmed up.
WARMUP_MARGIN = timedelta(days=120)
TRADING_WEEK = 5 / 7  # share of calendar time the market is open
MAX_EQUITY_POINTS = 1000
# Strategy rules a run may change or switch off to measure them: they come with the run's config
# (the API and the CLI fill them via lock_config), not from engine_overrides.
TUNABLE_OVERRIDES = ("lock_levels", "lock_unit", "lock_trail")
INTRABAR_BATCH = 20_000  # M1 rows per read (add_intrabar)


def warmup_margin(cls: type[Strategy]) -> timedelta:
    """History to load before `start` for `cls`: at least WARMUP_MARGIN, and enough calendar time
    for its `warmup` bars on its own timeframe (B11: 120 days hold only ~86 D1 bars, so a D1
    strategy with a 120-bar warmup could not trade the first weeks of the period), with a quarter
    on top for holidays and gaps."""
    need = cls.warmup * TF_DELTA[cls.timeframe] / TRADING_WEEK * 1.25
    return max(WARMUP_MARGIN, need)


def strategy_rules(cls: type[Strategy]) -> dict[str, Any]:
    """The engine settings the strategy trades with live (its engine_overrides, without the profit
    lock), JSON-ready. A run starts from them and may change any of them; the run then records
    what differs from live. `trail_after_tp1` is added when set: after TP1 the rest trails
    instead of aiming at TP2."""
    rules = {
        k: list(v) if isinstance(v, tuple) else v
        for k, v in cls.engine_overrides.items()
        if k not in TUNABLE_OVERRIDES
    }
    if cls.trail_after_tp1:
        rules["trail_after_tp1"] = True
    return rules


def lock_config(lock: ProfitLock | None) -> dict[str, Any]:
    """EngineConfig fields for a profit lock (None = no lock)."""
    if lock is None:
        return {"lock_levels": None, "lock_unit": "R", "lock_trail": False}
    return {"lock_levels": lock.levels, "lock_unit": lock.unit, "lock_trail": lock.trail}


def intrabar_frame(config: EngineConfig, frames: dict[Any, pd.DataFrame]) -> pd.DataFrame | None:
    return frames.get("M1") if config.intrabar else None


async def add_intrabar(
    session: AsyncSession,
    frames: dict[Timeframe, pd.DataFrame],
    symbol: str,
    start: datetime,
    end: datetime,
) -> None:
    """frames["M1"] for intrabar exits when M1 candles exist (they start in 2021-09). Bars
    without M1 inside fall back to their own high/low, so a partial history still runs.

    Two years are ~700k rows: they are read as plain columns in batches, yielding to the event
    loop between batches, so an inline run (BACKTEST_INLINE) does not stall the API meanwhile."""
    stmt = (
        select(CandleRow.time, CandleRow.open, CandleRow.high, CandleRow.low)
        .where(
            CandleRow.symbol == symbol,
            CandleRow.timeframe == "M1",
            CandleRow.time >= start,
            CandleRow.time < end,
        )
        .order_by(CandleRow.time)
        .execution_options(yield_per=INTRABAR_BATCH)
    )
    parts: list[pd.DataFrame] = []
    result = await session.stream(stmt)
    async for batch in result.partitions():
        parts.append(pd.DataFrame(batch, columns=["time", "open", "high", "low"]))
        await asyncio.sleep(0)
    if not parts:
        return
    m1 = pd.concat(parts, ignore_index=True)
    m1["time"] = pd.to_datetime(m1["time"], utc=True)
    frames["M1"] = m1.set_index("time").astype(float)


async def load_frames(
    session: AsyncSession,
    symbol: str,
    timeframes: tuple[Timeframe, ...],
    start: datetime,
    end: datetime,
    *,
    derive_from_m1: bool = False,
    events: bool = False,
    warmup: timedelta = WARMUP_MARGIN,
) -> dict[Timeframe, pd.DataFrame]:
    """Candles per timeframe from the DB, from `warmup` before `start`. With derive_from_m1,
    every timeframe is resampled from stored M1 instead (e.g. while an import is still running
    and has not rebuilt them)."""
    frames: dict[Timeframe, pd.DataFrame] = {}
    m1: pd.DataFrame | None = None
    for tf in timeframes:
        if derive_from_m1:
            if m1 is None:
                m1 = candles_to_frame(
                    await load_candles(session, symbol, "M1", start - warmup, end)
                )
            if m1.empty:
                raise ValueError(f"No M1 candles for {symbol} to derive {tf}")
            frames[tf] = resample(m1, tf)
            continue
        candles = await load_candles(session, symbol, tf, start - warmup, end)
        if not candles:
            raise ValueError(f"No {tf} candles for {symbol} in {start:%Y-%m-%d}…{end:%Y-%m-%d}")
        frames[tf] = candles_to_frame(candles)
    if events:
        from app.data.events import EVENTS_KEY, load_event_frame

        frames[EVENTS_KEY] = await load_event_frame(session, start - warmup, end)
    return frames


def downsample_equity(
    equity: pd.Series, max_points: int = MAX_EQUITY_POINTS
) -> dict[str, list[float]]:
    if len(equity) > max_points:
        step = len(equity) / max_points
        keep = sorted({int(i * step) for i in range(max_points)} | {len(equity) - 1})
        equity = equity.iloc[keep]
    return {
        "t": [int(t.timestamp()) for t in equity.index],
        "v": [round(float(v), 2) for v in equity.to_numpy()],
    }


def execute(
    strategy_name: str,
    params: dict[str, Any],
    frames: dict[Timeframe, pd.DataFrame],
    start: datetime,
    end: datetime,
    costs: CostModel,
    config: EngineConfig,
    mode: str = "single",
    grid: dict[str, Any] | None = None,
    apply_rules: bool = True,
) -> BacktestResult | WalkForwardResult:
    """CPU-bound part; runs in a worker thread. `apply_rules`: put the strategy's live rules (time
    stop…) over `config`; False when `config` already holds the settings to run (an API run, where
    the person may have changed them)."""
    cls = REGISTRY[strategy_name]
    if apply_rules:
        rules = {k: v for k, v in cls.engine_overrides.items() if k not in TUNABLE_OVERRIDES}
        config = replace(config, **rules)
    s, e = pd.Timestamp(start), pd.Timestamp(end)
    if mode == "walk_forward":
        g = grid or {}
        return walk_forward(
            cls,
            frames,
            g.get("values", {}),
            start=s,
            end=e,
            costs=costs,
            config=config,
            train_months=g.get("train_months", 12),
            test_months=g.get("test_months", 3),
            base_params=params,
            intrabar=intrabar_frame(config, frames),
        )
    strategy = cls(params)
    return run_backtest(
        strategy,
        strategy.prepare(frames),
        costs,
        config,
        start=s,
        end=e,
        intrabar=intrabar_frame(config, frames),
    )


async def execute_run(sessions: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> None:
    async with sessions() as s:
        run = await s.get(BacktestRun, run_id)
        if run is None:
            raise ValueError(f"backtest run {run_id} not found")
        run.status, run.started_at = "running", datetime.now(UTC)
        await s.commit()
        spec = (
            run.strategy,
            dict(run.params),
            as_utc(run.start),
            as_utc(run.end),
            run.symbol,
            dict(run.costs),
            dict(run.config),
            run.mode,
            run.grid,
        )

    strategy_name, params, start, end, symbol, costs_d, config_d, mode, grid = spec
    try:
        cls = REGISTRY[strategy_name]
        known = EngineConfig.__dataclass_fields__  # a run stored by an older version may differ
        config = EngineConfig(**{k: v for k, v in config_d.items() if k in known})
        # Runs from this version store the settings to run (strategy rules as defaults, changed
        # or not); older runs get the strategy's rules applied, as they did when stored.
        resolved = "strategy_rules" in config_d
        timeframes: tuple[Timeframe, ...] = (cls.timeframe, *cls.higher_timeframes)
        async with sessions() as s:
            frames = await load_frames(
                s,
                symbol,
                timeframes,
                start,
                end,
                events=cls.needs_events,
                warmup=warmup_margin(cls),
            )
            if config.intrabar and "M1" not in frames:
                await add_intrabar(s, frames, symbol, start, end)
        costs = CostModel(
            **{**costs_d, "wide_hours_utc": tuple(costs_d.get("wide_hours_utc", (21, 22, 23, 0)))}
        )
        result = await asyncio.to_thread(
            execute,
            strategy_name,
            params,
            frames,
            start,
            end,
            costs,
            config,
            mode,
            grid,
            not resolved,
        )
        update: dict[str, Any] = {"status": "done", "finished_at": datetime.now(UTC), "error": None}
        if isinstance(result, WalkForwardResult):
            from app.backtest.metrics import equity_from_trades

            first = (
                pd.Timestamp(result.windows[0].test_start, tz="UTC")
                if result.windows
                else pd.Timestamp(start)
            )
            update |= {
                "metrics": result.oos_metrics.to_dict(),
                "trades": {"items": [t.to_dict() for t in result.oos_trades]},
                "windows": {"items": [w.__dict__ for w in result.windows]},
                "equity": downsample_equity(
                    equity_from_trades(result.oos_trades, config.initial_balance, first)
                ),
                "stats": {"windows": len(result.windows)},
            }
        else:
            update |= {
                "metrics": compute_metrics(
                    result.trades, result.equity, result.initial_balance, result.marked
                ).to_dict(),
                "trades": {"items": [t.to_dict() for t in result.trades]},
                "equity": downsample_equity(result.equity),
                "stats": {"signals": result.signals, "skipped": result.skipped},
            }
    except Exception as exc:
        log.exception("backtest_failed", run_id=str(run_id))
        update = {
            "status": "failed",
            "finished_at": datetime.now(UTC),
            "error": f"{type(exc).__name__}: {exc}"[:2000],
        }
        if not isinstance(exc, ValueError):
            update["error"] += "\n" + traceback.format_exc(limit=3)[-1500:]
    async with sessions() as s:
        run = await s.get(BacktestRun, run_id)
        assert run is not None  # noqa: S101
        for key, value in update.items():
            setattr(run, key, value)
        await s.commit()
    log.info("backtest_finished", run_id=str(run_id), status=update["status"])
