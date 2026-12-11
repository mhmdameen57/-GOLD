"""Overnight financing (swap): rollover counting, the amount, and how the engine charges it."""

from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.backtest.robustness import doubled
from app.strategies.base import BarContext, Reason, Strategy, Vote

NO_FRICTION = {"spread_normal": 0, "spread_wide": 0, "commission_per_lot": 0, "max_slippage": 0}


def nights(costs: CostModel, a: str, b: str) -> float:
    r = costs.rollovers(pd.DatetimeIndex([a, b], tz="UTC"))
    return float(r[1] - r[0])


def test_rollover_nights_count_the_triple_weekday_and_skip_the_weekend() -> None:
    c = CostModel()
    # January (EST): the rollover is 22:00 UTC.
    assert nights(c, "2024-01-02 10:00", "2024-01-02 21:59") == 0  # same session
    assert nights(c, "2024-01-02 10:00", "2024-01-02 22:00") == 1  # Tuesday rollover
    assert nights(c, "2024-01-03 10:00", "2024-01-03 23:00") == 3  # Wednesday counts 3
    assert nights(c, "2024-01-05 10:00", "2024-01-08 10:00") == 1  # Fri → Mon: only Friday's
    assert nights(c, "2024-01-01 10:00", "2024-01-08 10:00") == 7  # a whole week = 7 nights
    # July (EDT): the rollover moves to 21:00 UTC.
    assert nights(c, "2024-07-02 10:00", "2024-07-02 21:00") == 1
    assert nights(c, "2024-07-02 10:00", "2024-07-02 20:59") == 0
    # A daily bar opens at the rollover: held from one open to the next = one night.
    assert nights(c, "2024-01-02 22:00", "2024-01-03 22:00") == 3  # over Wednesday's
    assert nights(CostModel(swap_triple_weekday=4), "2024-01-02 22:00", "2024-01-03 22:00") == 1


def test_swap_amount_is_an_annual_rate_on_the_notional() -> None:
    c = CostModel(swap_long_pct=7.0, swap_short_pct=-1.0)
    assert c.swap("BUY", 1, 4000.0, 100) == pytest.approx(0.07 / 360 * 4000 * 100)  # $77.78/lot
    assert c.swap("SELL", 3, 4000.0, 100) == pytest.approx(-0.01 / 360 * 3 * 4000 * 100)
    assert not CostModel(swap_long_pct=0, swap_short_pct=0).has_swap


def test_doubled_costs_double_the_swap() -> None:
    c = doubled(CostModel())
    assert (c.swap_long_pct, c.swap_short_pct) == (14.0, 4.0)


class OneTrade(Strategy):
    name = "one_trade"
    timeframe = "H1"
    warmup = 0

    def __init__(self, vote: Vote) -> None:
        super().__init__()
        self.vote = vote

    def prepare(self, frames: dict[Any, pd.DataFrame]) -> pd.DataFrame:
        return frames["H1"]

    def candidates(self, features: pd.DataFrame) -> Any:
        mask = np.zeros(len(features), dtype=bool)
        mask[0] = True
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        return self.vote


def flat_bars(n: int) -> pd.DataFrame:
    idx = pd.date_range("2024-01-02 10:00", periods=n, freq="1h", tz="UTC", name="time")
    return pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}, index=idx)


@pytest.mark.parametrize(("direction", "stop", "pct"), [("BUY", 90.0, 7.0), ("SELL", 110.0, 2.0)])
def test_engine_charges_the_swap_for_the_nights_held(
    direction: str, stop: float, pct: float
) -> None:
    vote = Vote(direction, 100, stop, (200.0 if direction == "BUY" else 1.0,), 0.7, (Reason("t"),))  # type: ignore[arg-type]
    config = EngineConfig(initial_balance=10_000, exit_mode="tp1", max_hold_bars=48)
    costs = CostModel(**NO_FRICTION)
    res = run_backtest(OneTrade(vote), flat_bars(60), costs, config)
    (t,) = res.trades
    assert t.entry_time == pd.Timestamp("2024-01-02 11:00", tz="UTC")
    assert t.exit_time == pd.Timestamp("2024-01-04 10:00", tz="UTC")
    # 0.1 lot = 10 oz at $100, held over Tuesday's (1) and Wednesday's (3) rollovers.
    expected = pct / 100 / 360 * 4 * 100 * 10
    assert t.swap == pytest.approx(expected)
    assert t.pnl == pytest.approx(-expected)  # the price did not move
    assert t.to_dict()["swap"] == round(expected, 2)
    # The marked equity accrues it while open (before the last close it is 1 + 3 nights in).
    assert res.marked.iloc[-1] == pytest.approx(10_000 - expected)
    free = run_backtest(
        OneTrade(vote),
        flat_bars(60),
        CostModel(**NO_FRICTION, swap_long_pct=0, swap_short_pct=0),
        config,
    )
    assert free.trades[0].swap == 0 and free.trades[0].pnl == 0
