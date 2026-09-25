"""Robustness report: each check on hand-checkable inputs, plus one end-to-end run."""

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import Exit, Trade
from app.backtest.robustness import (
    Criteria,
    RandomDirection,
    analyze,
    by_year,
    doubled,
    log_experiment,
    monte_carlo,
    neighbours,
)
from app.data.resample import resample
from app.strategies import LondonBreakout, TrendPullback
from app.strategies.base import Reason, Vote
from tests.unit.analysis.helpers import random_walk


def trade(year: int, pnl: float) -> Trade:
    t = pd.Timestamp(f"{year}-06-01", tz="UTC")
    tr = Trade("BUY", t, t, 2000.0, 1990.0, (2015.0,), 0.1, 100.0, 0.6, [])
    tr.exits.append(Exit(t + pd.Timedelta(hours=2), 2010.0, 0.1, "tp1"))
    tr.pnl = pnl
    return tr


def test_by_year_groups_by_exit_year() -> None:
    rows = by_year([trade(2022, 100), trade(2022, -50), trade(2023, -30)], 10_000)
    assert [(r["year"], r["trades"], r["net"]) for r in rows] == [(2022, 2, 50), (2023, 1, -30)]
    assert rows[0]["profit_factor"] == 2.0


def test_monte_carlo_is_reproducible_and_brackets_the_outcome() -> None:
    trades = [trade(2022, p) for p in [100, -50, 80, -40, 120, -60] * 10]
    a = monte_carlo(trades, 10_000, runs=500)
    assert a == monte_carlo(trades, 10_000, runs=500)
    assert 0 < a["max_drawdown_p50"] <= a["max_drawdown_p95"]
    assert a["return_p05"] <= a["return_p50"] and 0 <= a["probability_of_loss"] < 0.5
    assert monte_carlo([], 10_000) == {"runs": 0}


def test_neighbours_move_one_numeric_parameter_at_a_time() -> None:
    rows = neighbours(LondonBreakout, {"window_start": 8})
    by_param = {(r["param"], r["value"]) for r in rows}
    assert ("window_start", 7) in by_param and ("window_start", 9) in by_param
    assert ("rr1", 1.2) in by_param and ("rr1", 1.8) in by_param
    for r in rows:  # everything else stays at the base values
        changed = {
            k
            for k, v in r["params"].items()
            if v != LondonBreakout.Params(window_start=8).model_dump()[k]
        }
        assert changed == {r["param"]}


def test_random_direction_mirrors_stop_and_targets() -> None:
    vote = Vote("BUY", 2000.0, 1990.0, (2015.0, 2030.0), 0.6, (Reason("x"),))
    inner = SimpleNamespace(evaluate=lambda ctx: vote, candidates=lambda f: np.array([True]))
    flips = []
    for seed in range(40):
        v = RandomDirection(inner, seed).evaluate(None)  # type: ignore[arg-type]
        flips.append(v.direction)
        if v.direction == "SELL":
            assert v.stop_loss == 2010.0 and v.take_profits == (1985.0, 1970.0)
            assert v.risk == vote.risk and v.risk_reward == vote.risk_reward
    assert {"BUY", "SELL"} == set(flips)


def test_doubled_costs() -> None:
    c = doubled(CostModel())
    assert c.spread_normal == 0.6 and c.commission_per_lot == 14.0 and c.max_slippage == 0.2


def test_analyze_end_to_end_keeps_the_holdout_out() -> None:
    h1 = random_walk(24 * 500, seed=11)
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    start, end = h1.index[0].to_pydatetime(), h1.index[-1].to_pydatetime()
    report = analyze("trend_pullback", {}, frames, start, end, holdout_months=3, random_runs=5)
    dev_end = pd.Timestamp(report["development_period"][1], tz="UTC")
    assert dev_end <= pd.Timestamp(end) - pd.DateOffset(months=3) + pd.Timedelta(days=1)
    assert "holdout" not in report  # only with final=True
    assert set(report["checks"]) == {
        "enough_trades",
        "positive_years",
        "parameter_plateau",
        "double_costs",
        "monte_carlo_drawdown",
        "beats_random_direction",
    }
    assert report["robust"] == all(report["checks"].values())
    assert report["criteria"] == Criteria().__dict__

    final = analyze(
        "trend_pullback", {}, frames, start, end, holdout_months=3, random_runs=2, final=True
    )
    assert "trades" in final["holdout"]
    assert TrendPullback  # registered


def test_experiment_log_counts_trials_per_strategy(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "experiments.jsonl"
    report = {
        "strategy": "london_breakout",
        "params": {"rr1": 1.5},
        "development_period": ["2022-01-01", "2026-03-19"],
        "summary": {"trades": 10},
        "checks": {"enough_trades": False},
        "robust": False,
    }
    assert log_experiment(report, "h1", path) == 1
    assert log_experiment(report, "h2", path) == 2
    assert log_experiment({**report, "strategy": "sr_bounce"}, "h", path) == 1
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert [x["trial"] for x in lines] == [1, 2, 1] and lines[1]["hypothesis"] == "h2"


@pytest.mark.parametrize("value", [0, 1])
def test_criteria_are_frozen(value: int) -> None:
    with pytest.raises(AttributeError):
        Criteria().min_trades = value  # type: ignore[misc]
