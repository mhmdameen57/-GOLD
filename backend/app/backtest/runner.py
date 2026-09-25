"""Load candles from the database, run a backtest or walk-forward, and store the result."""

import asyncio
import traceback
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig, run_backtest
from app.backtest.metrics import compute_metrics
from app.backtest.walk_forward import WalkForwardResult, walk_forward
from app.data.repository import load_candles
from app.data.resample import candles_to_frame, resample
from app.data.types import Timeframe, as_utc
from app.models.backtest import BacktestRun
from app.strategies import REGISTRY

log = structlog.get_logger()

# History loaded before `start` so indicators (EMA200 on H4 ≈ 34 days) are warmed up.
WARMUP_MARGIN = timedelta(days=120)
MAX_EQUITY_POINTS = 1000


async def load_frames(
    session: AsyncSession,
    symbol: str,
    timeframes: tuple[Timeframe, ...],
    start: datetime,
    end: datetime,
    *,
    derive_from_m1: bool = False,
    events: bool = False,
) -> dict[Timeframe, pd.DataFrame]:
    """Candles per timeframe from the DB. With derive_from_m1, every timeframe is resampled
    from stored M1 instead (e.g. while an import is still running and has not rebuilt them)."""
    frames: dict[Timeframe, pd.DataFrame] = {}
    m1: pd.DataFrame | None = None
    for tf in timeframes:
        if derive_from_m1:
            if m1 is None:
                m1 = candles_to_frame(
                    await load_candles(session, symbol, "M1", start - WARMUP_MARGIN, end)
                )
            if m1.empty:
                raise ValueError(f"No M1 candles for {symbol} to derive {tf}")
            frames[tf] = resample(m1, tf)
            continue
        candles = await load_candles(session, symbol, tf, start - WARMUP_MARGIN, end)
        if not candles:
            raise ValueError(f"No {tf} candles for {symbol} in {start:%Y-%m-%d}…{end:%Y-%m-%d}")
        frames[tf] = candles_to_frame(candles)
    if events:
        from app.data.events import EVENTS_KEY, load_event_frame

        frames[EVENTS_KEY] = await load_event_frame(session, start - WARMUP_MARGIN, end)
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
) -> BacktestResult | WalkForwardResult:
    """CPU-bound part; runs in a worker thread."""
    cls = REGISTRY[strategy_name]
    config = replace(config, **cls.engine_overrides)  # the strategy's own rules (time stop…)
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
        )
    strategy = cls(params)
    return run_backtest(strategy, strategy.prepare(frames), costs, config, start=s, end=e)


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
        async with sessions() as s:
            frames = await load_frames(
                s,
                symbol,
                (cls.timeframe, *cls.higher_timeframes),
                start,
                end,
                events=cls.needs_events,
            )
        costs = CostModel(
            **{**costs_d, "wide_hours_utc": tuple(costs_d.get("wide_hours_utc", (21, 22, 23, 0)))}
        )
        config = EngineConfig(**config_d)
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
                    result.trades, result.equity, result.initial_balance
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
