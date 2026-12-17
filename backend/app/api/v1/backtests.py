"""Strategies and backtests API (P2-T12).

POST /backtests queues a run (202) and a Celery worker executes it; poll GET /backtests/{id}.
"""

import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig
from app.backtest.metrics import eligibility
from app.backtest.runner import fixed_rules, lock_config
from app.backtest.walk_forward import MAX_GRID, expand_grid
from app.config import get_settings
from app.core.errors import AppError
from app.data.types import as_utc
from app.db import get_session
from app.models.backtest import BacktestRun
from app.risk.profit_lock import LockMode, check_levels, resolve
from app.risk.sizing import MAX_RISK_PERCENT
from app.strategies import REGISTRY
from app.strategies.base import Strategy

router = APIRouter(tags=["backtests"])

Enqueue = Callable[[uuid.UUID], None]


_inline_tasks: set[asyncio.Task[None]] = set()  # keep references so tasks aren't GC'd


def get_enqueuer() -> Enqueue:
    if get_settings().backtest_inline:
        if get_settings().is_production:
            raise AppError("MISCONFIGURED", "BACKTEST_INLINE is not allowed in production", 500)

        def run_inline(run_id: uuid.UUID) -> None:
            from app.backtest.runner import execute_run
            from app.db import get_sessionmaker

            task = asyncio.create_task(execute_run(get_sessionmaker(), run_id))
            _inline_tasks.add(task)
            task.add_done_callback(_inline_tasks.discard)

        return run_inline

    def enqueue(run_id: uuid.UUID) -> None:
        from app.workers.tasks import run_backtest_task

        run_backtest_task.delay(str(run_id))

    return enqueue


# --- Strategies -------------------------------------------------------------------------


class StrategyInfo(BaseModel):
    name: str
    timeframe: str
    higher_timeframes: list[str]
    params_schema: dict[str, Any]
    defaults: dict[str, Any]
    # The strategy's own profit lock in R (ProfitLock.to_dict), or None when it has none.
    profit_lock: dict[str, Any] | None
    # Engine settings the strategy fixes (exit mode, time stop, daily guards…): a run's own
    # value for them is ignored, so the backtest page locks those fields.
    fixed_rules: dict[str, Any]


def _own_lock(cls: type[Strategy]) -> dict[str, Any] | None:
    lock = cls.profit_lock()
    return None if lock is None else lock.to_dict()


@router.get("/strategies", response_model=list[StrategyInfo])
async def list_strategies() -> list[StrategyInfo]:
    return [
        StrategyInfo(
            name=name,
            timeframe=cls.timeframe,
            higher_timeframes=list(cls.higher_timeframes),
            params_schema=cls.Params.model_json_schema(),
            defaults=cls.Params().model_dump(),
            profit_lock=_own_lock(cls),
            fixed_rules=fixed_rules(cls),
        )
        for name, cls in sorted(REGISTRY.items())
    ]


# --- Backtests ---------------------------------------------------------------------------


class CostsIn(BaseModel):
    spread_normal: float = Field(0.30, ge=0, le=10)
    spread_wide: float = Field(0.60, ge=0, le=20)
    commission_per_lot: float = Field(7.0, ge=0, le=100)
    max_slippage: float = Field(0.10, ge=0, le=10)


Pips = Annotated[float, Field(ge=0, le=10_000)]


class ConfigIn(BaseModel):
    initial_balance: float = Field(10_000, gt=0, le=100_000_000)
    risk_percent: float = Field(1.0, gt=0, le=float(MAX_RISK_PERCENT))
    exit_mode: Literal["partial", "tp1", "tp2"] = "partial"
    partial_fraction: float = Field(0.5, gt=0, lt=1)
    max_hold_bars: int | None = Field(None, ge=1)
    # Profit lock (app.risk.profit_lock): the strategy's own rule in R, these pip levels
    # ([trigger, locked], up to 2, optionally stepping on), or off.
    profit_lock: LockMode = "strategy"
    lock_levels: list[tuple[Pips, Pips]] = Field(
        default_factory=lambda: [(200.0, 100.0)], min_length=1, max_length=2
    )
    lock_trail: bool = False
    # Manage open positions minute by minute (M1) so a bar's high/low order is known.
    intrabar: bool = True

    @model_validator(mode="after")
    def _levels(self) -> "ConfigIn":
        problem = check_levels(self.lock_levels) if self.profit_lock == "pips" else None
        if problem:
            raise ValueError(problem)
        return self


class BacktestIn(BaseModel):
    strategy: str
    start: datetime
    end: datetime
    mode: Literal["single", "walk_forward"] = "single"
    params: dict[str, Any] = {}
    grid: dict[str, list[Any]] | None = None
    train_months: int = Field(12, ge=3, le=36)
    test_months: int = Field(3, ge=1, le=12)
    costs: CostsIn = CostsIn()
    config: ConfigIn = ConfigIn()

    @model_validator(mode="after")
    def _check(self) -> "BacktestIn":
        if self.strategy not in REGISTRY:
            raise ValueError(f"unknown strategy {self.strategy!r}; available: {sorted(REGISTRY)}")
        if as_utc(self.end) <= as_utc(self.start):
            raise ValueError("end must be after start")
        cls = REGISTRY[self.strategy]
        cls.Params(**self.params)  # raises on unknown/invalid params
        if self.mode == "walk_forward":
            combos = expand_grid(self.grid or {})  # raises above MAX_GRID
            for combo in combos:
                cls.Params(**{**self.params, **combo})
        return self


class BacktestSummary(BaseModel):
    id: uuid.UUID
    created_at: datetime
    status: str
    mode: str
    strategy: str
    start: datetime
    end: datetime
    metrics: dict[str, Any] | None
    eligibility: dict[str, Any] | None
    error: str | None


class BacktestDetail(BacktestSummary):
    started_at: datetime | None
    finished_at: datetime | None
    params: dict[str, Any]
    grid: dict[str, Any] | None
    costs: dict[str, Any]
    config: dict[str, Any]
    stats: dict[str, Any] | None
    equity: dict[str, Any] | None
    windows: list[dict[str, Any]] | None
    trade_count: int


class TradesPage(BaseModel):
    items: list[dict[str, Any]]
    total: int


def _summary(run: BacktestRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "created_at": as_utc(run.created_at),
        "status": run.status,
        "mode": run.mode,
        "strategy": run.strategy,
        "start": as_utc(run.start),
        "end": as_utc(run.end),
        "metrics": run.metrics,
        "eligibility": eligibility(run.metrics),
        "error": run.error,
    }


async def _get_run(session: AsyncSession, run_id: uuid.UUID) -> BacktestRun:
    run = await session.get(BacktestRun, run_id)
    if run is None:
        raise AppError("NOT_FOUND", "Backtest not found", 404)
    return run


@router.post("/backtests", response_model=BacktestSummary, status_code=202)
async def create_backtest(
    body: BacktestIn,
    session: Annotated[AsyncSession, Depends(get_session)],
    enqueue: Annotated[Enqueue, Depends(get_enqueuer)],
) -> dict[str, Any]:
    costs = {**CostModel().to_dict(), **body.costs.model_dump()}
    c = body.config
    cls = REGISTRY[body.strategy]
    lock = resolve(c.profit_lock, c.lock_levels, c.lock_trail, cls)
    requested = {
        **EngineConfig().to_dict(),
        **c.model_dump(exclude={"profit_lock", "lock_levels", "lock_trail"}),
        **lock_config(lock),
    }
    # The run stores what it executes: the strategy's own rules win over the request (the runner
    # applies them too). What was asked and not applied is kept, so the page can say so.
    rules = fixed_rules(cls)
    engine_rules = {k: v for k, v in rules.items() if k in requested}
    config = {
        **requested,
        **engine_rules,
        "fixed_by_strategy": rules,
        # Only values the request set itself (not defaults it never chose).
        "ignored_by_strategy": {
            k: requested[k]
            for k, v in engine_rules.items()
            if k in c.model_fields_set and requested[k] != v
        },
    }
    run = BacktestRun(
        strategy=body.strategy,
        mode=body.mode,
        symbol=get_settings().symbol,
        start=as_utc(body.start),
        end=as_utc(body.end),
        params=body.params,
        grid=(
            {
                "values": body.grid or {},
                "train_months": body.train_months,
                "test_months": body.test_months,
            }
            if body.mode == "walk_forward"
            else None
        ),
        costs=costs,
        config=config,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)
    enqueue(run.id)
    return _summary(run)


@router.get("/backtests", response_model=list[BacktestSummary])
async def list_backtests(
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[dict[str, Any]]:
    rows = await session.scalars(
        select(BacktestRun).order_by(BacktestRun.created_at.desc()).limit(limit)
    )
    return [_summary(r) for r in rows]


@router.get("/backtests/{run_id}", response_model=BacktestDetail)
async def get_backtest(
    run_id: uuid.UUID, session: Annotated[AsyncSession, Depends(get_session)], response: Response
) -> dict[str, Any]:
    run = await _get_run(session, run_id)
    if run.status in ("queued", "running"):
        response.headers["Retry-After"] = "2"
    return {
        **_summary(run),
        "started_at": as_utc(run.started_at) if run.started_at else None,
        "finished_at": as_utc(run.finished_at) if run.finished_at else None,
        "params": run.params,
        "grid": run.grid,
        "costs": run.costs,
        "config": run.config,
        "stats": run.stats,
        "equity": run.equity,
        "windows": (run.windows or {}).get("items"),
        "trade_count": len((run.trades or {}).get("items", [])),
    }


@router.get("/backtests/{run_id}/trades", response_model=TradesPage)
async def get_backtest_trades(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> dict[str, Any]:
    run = await _get_run(session, run_id)
    items = (run.trades or {}).get("items", [])
    return {"items": items[offset : offset + limit], "total": len(items)}


__all__ = ["MAX_GRID", "router"]
