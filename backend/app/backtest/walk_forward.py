"""Walk-forward optimisation (P2-T11).

Rolling windows: optimise on `train_months`, then trade the next `test_months` with the chosen
parameters, and slide forward by `test_months`. Only the out-of-sample (OOS) trades count toward
the verdict. The grid is capped at MAX_GRID combinations to limit overfitting.

The test windows form one account (B2): the balance carries from window to window, a trade
still open at a window's end runs to its own exit (a trend trade is not cut at the boundary),
and the final, shorter window is traded too.
"""

import itertools
import math
from dataclasses import dataclass, field, replace
from typing import Any

import pandas as pd

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, Trade, run_backtest
from app.backtest.metrics import Metrics, compute_metrics, equity_from_trades
from app.data.types import Timeframe
from app.strategies.base import Strategy

MAX_GRID = 50


@dataclass
class WindowResult:
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    params: dict[str, Any]
    train_metrics: dict[str, Any]
    test_metrics: dict[str, Any]


@dataclass
class WalkForwardResult:
    strategy: str
    windows: list[WindowResult]
    oos_trades: list[Trade] = field(repr=False)
    oos_metrics: Metrics
    oos_marked: pd.Series | None = field(default=None, repr=False)


def expand_grid(grid: dict[str, list[Any]]) -> list[dict[str, Any]]:
    keys = list(grid)
    combos = [dict(zip(keys, values, strict=True)) for values in itertools.product(*grid.values())]
    if len(combos) > MAX_GRID:
        raise ValueError(f"{len(combos)} parameter combinations > {MAX_GRID} (overfitting guard)")
    return combos or [{}]


def _score(m: Metrics, min_trades: int) -> tuple[float, int]:
    """Objective: profit factor with enough trades; ties broken by trade count. No losing trade
    (PF undefined) ranks first if it made money and last if it did not, rather than as an
    arbitrary PF of 10 (B12)."""
    if m.trades < min_trades:
        return (-1.0, m.trades)
    pf = m.profit_factor
    if pf is None:
        pf = math.inf if m.gross_profit > 0 else 0.0
    return (pf, m.trades)


def walk_forward(
    strategy_cls: type[Strategy],
    frames: dict[Timeframe, pd.DataFrame],
    grid: dict[str, list[Any]],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    train_months: int = 12,
    test_months: int = 3,
    min_trades: int = 20,
    costs: CostModel | None = None,
    config: EngineConfig | None = None,
    base_params: dict[str, Any] | None = None,
    intrabar: pd.DataFrame | None = None,
) -> WalkForwardResult:
    """ase_params are fixed for every combination; grid values override them."""
    costs = costs or CostModel()
    config = config or EngineConfig()
    combos = [{**(base_params or {}), **combo} for combo in expand_grid(grid)]
    # Features are causal, so each parameter set is prepared once over the whole history.
    prepared = []
    for params in combos:
        strat = strategy_cls(params)
        prepared.append((params, strat, strat.prepare(frames)))

    windows: list[WindowResult] = []
    oos: list[Trade] = []
    marks: list[pd.Series] = []
    balance = config.initial_balance
    t0 = start
    while balance > 0:
        train_end = t0 + pd.DateOffset(months=train_months)
        if train_end >= end:
            break
        # The last window may be shorter: its months are out of sample too.
        test_end = min(train_end + pd.DateOffset(months=test_months), end)
        best: tuple[tuple[float, int], dict[str, Any], Strategy, pd.DataFrame, Metrics] | None = (
            None
        )
        for params, strat, feats in prepared:
            res = run_backtest(
                strat, feats, costs, config, start=t0, end=train_end, intrabar=intrabar
            )
            m = compute_metrics(res.trades, res.equity, res.initial_balance, res.marked)
            score = _score(m, min_trades)
            if best is None or score > best[0]:
                best = (score, params, strat, feats, m)
        assert best is not None  # noqa: S101 - combos is never empty
        _, params, strat, feats, train_m = best
        # One continuous account: the balance carries over, a trade open at the window's end
        # runs to its own exit, and the next window enters only once that trade has closed.
        opens = max(train_end, oos[-1].exit_time) if oos else train_end
        test = run_backtest(
            strat,
            feats,
            costs,
            replace(config, initial_balance=balance),
            start=opens,
            end=end,
            entries_until=test_end,
            intrabar=intrabar,
        )
        test_m = compute_metrics(test.trades, test.equity, test.initial_balance, test.marked)
        oos.extend(test.trades)
        marks.append(test.marked)
        balance += sum(t.pnl for t in test.trades)
        windows.append(
            WindowResult(
                train_start=t0.date().isoformat(),
                train_end=train_end.date().isoformat(),
                test_start=train_end.date().isoformat(),
                test_end=pd.Timestamp(test_end).date().isoformat(),
                params=params,
                train_metrics=train_m.to_dict(),
                test_metrics=test_m.to_dict(),
            )
        )
        t0 = t0 + pd.DateOffset(months=test_months)

    first_test = pd.Timestamp(windows[0].test_start, tz="UTC") if windows else start
    equity = equity_from_trades(oos, config.initial_balance, first_test)
    # The windows share one balance, so their marked equity joins into one curve.
    marks = [m for m in marks if not m.empty]
    oos_marked = pd.concat(marks) if marks else None
    return WalkForwardResult(
        strategy=strategy_cls.name,
        windows=windows,
        oos_trades=oos,
        oos_metrics=compute_metrics(oos, equity, config.initial_balance, oos_marked),
        oos_marked=oos_marked,
    )
