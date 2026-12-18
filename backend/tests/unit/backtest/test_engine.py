from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.backtest.metrics import compute_metrics
from app.data.resample import resample
from app.data.types import Timeframe
from app.strategies.base import BarContext, Reason, Strategy, Vote
from app.strategies.trend_pullback import TrendPullback
from tests.unit.analysis.helpers import random_walk

FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)


class Scripted(Strategy):
    """Emits the given votes at the given bar indices."""

    name = "scripted"
    timeframe: Timeframe = "H1"
    warmup = 0

    def __init__(self, votes: dict[int, Vote]) -> None:
        super().__init__()
        self.votes = votes

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        return frames["H1"]

    def candidates(self, features: pd.DataFrame) -> Any:
        mask = np.zeros(len(features), dtype=bool)
        mask[list(self.votes)] = True
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        return self.votes.get(ctx.i)


def bars(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-02 10:00", periods=len(rows), freq="1h", tz="UTC", name="time")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def buy(entry: float = 100, sl: float = 99, tps: tuple[float, ...] = (101.5, 103)) -> Vote:
    return Vote("BUY", entry, sl, tps, 0.7, (Reason("test"),))


def sell(entry: float = 100, sl: float = 101, tps: tuple[float, ...] = (98.5, 97)) -> Vote:
    return Vote("SELL", entry, sl, tps, 0.7, (Reason("test"),))


def run(rows, votes, costs=FREE, risk_percent=1.0, **cfg):  # type: ignore[no-untyped-def]
    df = bars(rows)
    config = EngineConfig(initial_balance=10_000, risk_percent=risk_percent, **cfg)
    return run_backtest(Scripted(votes), df, costs, config)


FLAT = (100, 100.2, 99.8, 100)


def test_stop_loss_costs_one_r() -> None:
    res = run([FLAT, (100, 100.2, 98.5, 98.8)], {0: buy()})
    [t] = res.trades
    assert t.entry_time == bars([FLAT, FLAT]).index[1]  # next bar's open
    assert t.entry_price == 100 and t.lots == 1.0  # $100 risk / ($1 × 100 oz)
    assert t.exit_reason == "sl" and t.exits[0].price == 99
    assert t.pnl == pytest.approx(-100) and t.r_multiple == pytest.approx(-1)
    assert res.equity.iloc[-1] == pytest.approx(9_900)


def test_partial_tp1_then_breakeven() -> None:
    rows = [FLAT, (100, 101.6, 99.9, 101.4), (101.4, 101.5, 99.9, 100.1)]
    [t] = run(rows, {0: buy()}).trades
    assert t.exit_reason == "tp1+be"
    assert [e.lots for e in t.exits] == [0.5, 0.5]
    assert t.pnl == pytest.approx(0.5 * 1.5 * 100)  # half at +1.5R, half at break-even
    assert t.r_multiple == pytest.approx(0.75)


BE = {"lock_levels": ((1.25, 0.5),)}


def test_profit_locked_before_tp1() -> None:
    # +1.3 R without TP1 (1.5 R), then back: the stop locked at +0.5 R closes it
    rows = [FLAT, (100, 101.3, 99.9, 101.2), (101.2, 101.2, 100.3, 100.4)]
    [t] = run(rows, {0: buy()}, **BE).trades
    assert t.exit_reason == "be" and t.exits[0].price == 100.5
    assert t.r_multiple == pytest.approx(0.5)
    [t] = run(rows, {0: buy()}).trades  # without the rule: still open at the end
    assert t.exit_reason == "end"


def test_tp1_keeps_the_locked_stop() -> None:
    rows = [
        FLAT,
        (100, 101.3, 99.9, 101.2),
        (101.2, 101.6, 100.9, 101.4),
        (101.4, 101.5, 100.4, 100.45),
    ]
    [t] = run(rows, {0: buy()}, **BE).trades
    assert t.exit_reason == "tp1+be"
    assert t.r_multiple == pytest.approx(0.5 * 1.5 + 0.5 * 0.5)  # not back to break-even


def test_profit_lock_in_pips_also_after_tp1() -> None:
    # 20 pips ($2) trigger, 10 pips ($1) locked: reached only after TP1 (+1.5 R at 101.5)
    rows = [
        FLAT,
        (100, 101.6, 99.9, 101.4),  # TP1: half closed, stop to break-even (100)
        (101.4, 102.1, 101.2, 101.9),  # +2.1: past the 20-pip trigger → stop to 101
        (101.9, 102.0, 100.9, 101.0),  # back through 101: the rest closes at +1 R
    ]
    pips = {"lock_levels": ((20, 10),), "lock_unit": "pips"}
    [t] = run(rows, {0: buy()}, **pips).trades
    assert t.exit_reason == "tp1+be"
    assert t.r_multiple == pytest.approx(0.5 * 1.5 + 0.5 * 1.0)
    [t] = run(rows, {0: buy()}).trades  # without it: the stop stays at break-even
    assert t.exit_reason == "tp1+end"


def test_two_levels_then_steps() -> None:
    # pips: +2 → entry, +4 → +2, then every 2 more → +2 more (1 pip = $0.10, risk $1)
    rows = [
        FLAT,
        (100, 100.25, 99.95, 100.2),  # +2.5 pips: level 1, stop to the entry
        (100.2, 100.65, 100.1, 100.6),  # +6.5: level 2 (+2) and one step → stop +4 (100.4)
        (100.6, 100.6, 100.35, 100.4),  # back through 100.4
    ]
    ladder = {"lock_levels": ((2, 0), (4, 2)), "lock_unit": "pips", "lock_trail": True}
    [t] = run(rows, {0: buy()}, **ladder).trades
    assert t.exit_reason == "be" and t.exits[0].price == pytest.approx(100.4)
    assert t.r_multiple == pytest.approx(0.4)
    no_steps = {**ladder, "lock_trail": False}  # stop stays at +2 pips (100.2): still open
    assert run(rows, {0: buy()}, **no_steps).trades[0].exit_reason == "end"


def test_intrabar_m1_resolves_which_came_first() -> None:
    # One H1 bar reaches +0.6 R (lock to the entry at +0.5 R) AND the stop: the M1 bars inside
    # it show the profit came first, so the stop was already at the entry.
    rows = [FLAT, (100, 100.6, 98.9, 99.5), FLAT]
    df = bars(rows)
    m1 = pd.DataFrame(
        [(100, 100.6, 100, 100.5), (100.5, 100.5, 98.9, 99.5)],
        columns=["open", "high", "low", "close"],
        index=pd.DatetimeIndex([df.index[1], df.index[1] + pd.Timedelta(minutes=1)], name="time"),
    )
    config = EngineConfig(initial_balance=10_000, lock_levels=((0.5, 0.0),))
    [coarse] = run_backtest(Scripted({0: buy()}), df, FREE, config).trades
    assert coarse.exit_reason == "sl" and coarse.r_multiple == pytest.approx(-1)  # stop first
    [fine] = run_backtest(Scripted({0: buy()}), df, FREE, config, intrabar=m1).trades
    assert fine.exit_reason == "be" and fine.r_multiple == pytest.approx(0)
    assert fine.exit_time == m1.index[1]


def test_tp1_and_tp2_in_the_same_bar() -> None:
    [t] = run([FLAT, (100, 103.5, 99.9, 103.2)], {0: buy()}).trades
    assert t.exit_reason == "tp1+tp2"
    assert t.r_multiple == pytest.approx(0.5 * 1.5 + 0.5 * 3)


def test_stop_wins_when_bar_hits_both() -> None:
    [t] = run([FLAT, (100, 103.5, 98.5, 101)], {0: buy()}).trades
    assert t.exit_reason == "sl" and t.r_multiple == pytest.approx(-1)


def test_gapped_stop_fills_at_the_worse_open() -> None:
    [t] = run([FLAT, FLAT, (98.0, 98.3, 97.5, 98.1)], {0: buy()}).trades
    assert t.exits[0].price == 98.0 and t.r_multiple == pytest.approx(-2)


def test_entry_gapping_through_stop_is_skipped() -> None:
    res = run([FLAT, (98.5, 99, 98, 98.8)], {0: buy()})
    assert res.trades == [] and res.skipped == {"gap_through_stop": 1} and res.signals == 1


def test_exit_modes() -> None:
    rows = [FLAT, (100, 101.6, 99.9, 101.4), (101.4, 103.1, 101, 103)]
    assert run(rows, {0: buy()}, exit_mode="tp1").trades[0].exit_reason == "tp1"
    t2 = run(rows, {0: buy()}, exit_mode="tp2").trades[0]
    assert t2.exit_reason == "tp2" and t2.r_multiple == pytest.approx(3)


def test_short_uses_ask_prices_and_costs_apply() -> None:
    costs = CostModel(spread_normal=0.2, spread_wide=0.2, commission_per_lot=7, max_slippage=0)
    # Bid high 100.85 + spread 0.2 = ask 101.05 ≥ stop 101 → stopped out on the ask.
    [t] = run([FLAT, (100, 100.85, 99.9, 100.5)], {0: sell()}, costs=costs).trades
    assert t.entry_price == 100  # sells fill at bid
    assert t.exit_reason == "sl" and t.exits[0].price == 101
    assert t.commission == pytest.approx(7 * t.lots)
    assert t.pnl == pytest.approx(-(1 * 100 * t.lots) - 7 * t.lots)


def test_buy_pays_the_spread_on_entry() -> None:
    costs = CostModel(spread_normal=0.3, spread_wide=0.3, commission_per_lot=0, max_slippage=0)
    [t] = run([FLAT, (100, 100.2, 99.9, 100.1)], {0: buy()}, costs=costs).trades
    assert t.entry_price == pytest.approx(100.3)
    assert t.exit_reason == "end"


def test_minimum_lot_skip_and_compounding() -> None:
    tiny = run(
        [FLAT, FLAT], {0: buy(sl=99.0)}, risk_percent=0.01
    )  # $1 budget → 0.01 lot × $1 = $1 ok
    assert tiny.trades[0].lots == 0.01
    none = run([FLAT, FLAT], {0: buy(entry=100, sl=50, tps=(175, 250))}, risk_percent=0.01)
    assert none.skipped == {"below_min_lot": 1}

    # Win then a second trade: size grows with equity.
    rows = [
        FLAT,
        (100, 101.6, 99.9, 101.5),
        (101.5, 103.2, 101.4, 103),
        FLAT,
        (100, 100.2, 98.5, 98.9),
    ]
    res = run(rows, {0: buy(), 3: buy()})
    assert len(res.trades) == 2
    assert res.trades[1].lots > res.trades[0].lots


def test_signal_on_the_exit_bar_is_allowed_but_not_overlapping() -> None:
    rows = [FLAT, (100, 100.2, 98.5, 98.8), FLAT, FLAT]
    res = run(rows, {0: buy(), 1: buy(entry=98.8, sl=97.8, tps=(100.3, 101.8))})
    assert [t.signal_time for t in res.trades] == [res.trades[0].signal_time, bars(rows).index[1]]


def test_entries_until_lets_an_open_trade_run_to_its_exit() -> None:
    """B2: a window boundary stops new entries, not a trade already running."""
    rows = [FLAT, FLAT, FLAT, (100, 101.6, 99.9, 101.4), (101.4, 103.1, 101, 103), FLAT]
    df = bars(rows)
    config = EngineConfig(initial_balance=10_000)
    votes = {0: buy(), 4: buy(entry=103, sl=102, tps=(104.5, 106))}
    res = run_backtest(Scripted(votes), df, FREE, config, entries_until=df.index[2])
    [t] = res.trades  # the signal at bar 4 is after the boundary: no second trade
    assert t.exit_reason == "tp1+tp2" and t.exit_time == df.index[4]
    cut = run_backtest(Scripted(votes), df, FREE, config, end=df.index[2])
    assert cut.trades[0].exit_reason == "end"  # what the old window edge did to it


def test_tp2_mode_only_skips_an_entry_beyond_tp2() -> None:
    """B9: opening past TP1 is fine when the whole position aims for TP2."""
    rows = [FLAT, (101.6, 101.8, 101.5, 101.7), (101.7, 103.2, 101.6, 103.1)]
    assert run(rows, {0: buy()}).skipped == {"gap_through_target": 1}  # partial: TP1 passed
    [t] = run(rows, {0: buy()}, exit_mode="tp2").trades
    assert t.entry_price == 101.6 and t.exit_reason == "tp2"


def test_a_lot_too_small_to_split_goes_on_to_tp2_at_break_even() -> None:
    """B9: 0.01 lot cannot be halved; like the live monitor it keeps the lot, stop to entry."""
    to_be = [FLAT, (100, 101.6, 99.9, 101.4), (101.4, 101.5, 99.9, 100.1)]
    [t] = run(to_be, {0: buy()}, risk_percent=0.01).trades
    assert t.lots == 0.01 and t.exit_reason == "be" and t.pnl == pytest.approx(0)
    to_tp2 = [FLAT, (100, 101.6, 99.9, 101.4), (101.4, 103.2, 101.2, 103.1)]
    [t] = run(to_tp2, {0: buy()}, risk_percent=0.01).trades
    assert t.exit_reason == "tp2" and t.r_multiple == pytest.approx(3)


def test_market_exits_pay_slippage() -> None:
    costs = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0.1)
    [t] = run([FLAT, FLAT, FLAT, FLAT], {0: buy()}, costs=costs, max_hold_bars=2).trades
    assert t.exit_reason == "time" and t.exits[0].price < 100  # below the bid close
    [t] = run([FLAT, FLAT], {0: sell()}, costs=costs).trades
    assert t.exit_reason == "end" and t.exits[0].price > 100


def test_a_blown_account_stops_the_run() -> None:
    """B9: equity at or below zero ends the run instead of raising a SizingError."""
    rows = [FLAT, FLAT, (40, 40.2, 39.8, 40), FLAT, FLAT]
    res = run(rows, {0: buy(), 3: buy(entry=40, sl=39, tps=(41.5, 43))}, risk_percent=2.0)
    assert res.trades[0].pnl < -10_000 and res.equity.iloc[-1] < 0
    assert len(res.trades) == 1 and res.skipped == {"account_blown": 1}


def test_max_hold_time_exit() -> None:
    [t] = run([FLAT, FLAT, FLAT, FLAT], {0: buy()}, max_hold_bars=2).trades
    assert t.exit_reason == "time" and t.exit_time == bars([FLAT] * 4).index[2]


def test_slippage_is_reproducible() -> None:
    costs = CostModel(max_slippage=0.1)
    a = run([FLAT, (100, 100.2, 98.5, 98.8)], {0: buy()}, costs=costs).trades[0]
    b = run([FLAT, (100, 100.2, 98.5, 98.8)], {0: buy()}, costs=costs).trades[0]
    assert a.pnl == b.pnl and a.entry_price > 100.3


def test_metrics_on_known_trades() -> None:
    rows = [FLAT, (100, 100.2, 98.5, 98.8), FLAT, (100, 103.5, 99.9, 103.2), FLAT]
    res = run(rows, {0: buy(), 2: buy()})
    m = compute_metrics(res.trades, res.equity, 10_000)
    assert m.trades == 2 and m.win_rate == 0.5
    assert m.gross_loss == pytest.approx(100)
    assert m.profit_factor == pytest.approx(m.gross_profit / 100)
    assert m.max_drawdown_pct == pytest.approx(1.0)  # 10,000 → 9,900
    assert m.longest_losing_streak == 1
    # After the loss equity is 9,900 → 0.99 lots, split 0.49 at TP1 (+1.5R) / 0.50 at TP2 (+3R).
    assert m.avg_r == pytest.approx((-1 + (0.49 * 1.5 + 0.50 * 3) / 0.99) / 2)


def test_drawdown_sees_the_floating_loss_of_a_trade_that_recovers() -> None:
    """B6: down 0.8 R at a bar close, then both targets: the account was 0.8 % under water."""
    rows = [FLAT, (100, 100.2, 99.1, 99.2), (99.2, 103.5, 99.1, 103.2)]
    res = run(rows, {0: buy()})
    [t] = res.trades
    assert t.exit_reason == "tp1+tp2"
    assert list(res.marked) == [pytest.approx(10_000 - 0.8 * 100)]  # 1 lot, $0.80 under
    assert compute_metrics(res.trades, res.equity, 10_000).max_drawdown_pct == 0
    m = compute_metrics(res.trades, res.equity, 10_000, res.marked)
    assert m.max_drawdown_pct == pytest.approx(0.8)


def test_sharpe_counts_the_sunday_evening_session() -> None:
    """B5: a trade closed on Sunday evening (New York) belongs to Monday's trading day."""
    from app.backtest.metrics import trading_day_closes

    eq = pd.Series(
        [10_000.0, 10_000.0, 10_100.0, 10_100.0],
        index=pd.DatetimeIndex(
            [
                "2024-01-04 15:00",
                "2024-01-05 20:00",  # Friday
                "2024-01-07 23:30",  # Sunday 18:30 New York: Monday on the server clock
                "2024-01-08 12:00",
            ],
            tz="UTC",
        ),
    )
    days = trading_day_closes(eq)
    assert list(days.index.strftime("%a %d")) == ["Thu 04", "Fri 05", "Mon 08"]
    assert days.pct_change().dropna().tolist() == pytest.approx([0.0, 0.01])


def test_no_lookahead_with_a_real_strategy() -> None:
    """Changing future prices must not change any decision made before them (P2-T09 DoD)."""
    h1 = random_walk(6000, seed=3)
    frames = {"H1": h1, "H4": resample(h1, "H4")}
    cut = h1.index[4000]
    strat = TrendPullback()
    base = run_backtest(strat, strat.prepare(frames), FREE, EngineConfig())
    assert len(base.trades) > 5, "scenario should produce trades"

    changed_h1 = h1.copy()
    changed_h1.loc[cut:, ["open", "high", "low", "close"]] *= 1.07
    frames2 = {"H1": changed_h1, "H4": resample(changed_h1, "H4")}
    other = run_backtest(strat, strat.prepare(frames2), FREE, EngineConfig())

    def before(res):  # type: ignore[no-untyped-def]
        return [t.to_dict() for t in res.trades if t.exit_time < cut]

    assert before(base) == before(other)


class Trailing(Scripted):
    trail_after_tp1 = True


def run_trailing(rows, votes, costs=FREE, **cfg):  # type: ignore[no-untyped-def]
    config = EngineConfig(initial_balance=10_000, risk_percent=1.0, **cfg)
    return run_backtest(Trailing(votes), bars(rows), costs, config)


def test_trail_after_tp1_has_no_tp2_and_follows_the_high() -> None:
    """As live (app.execution.monitor._trail): half at TP1, then the stop 1 R (the initial risk)
    under the best bid since, from the next bar; TP2 (103) is never taken."""
    rows = [
        FLAT,
        (100, 101.6, 99.9, 101.5),  # TP1 at 101.5: half out, stop to max(BE, 101.6 - 1) = 100.6
        (101.5, 104.0, 101.4, 103.9),  # beyond TP2, nothing closes; stop to 103.0
        (103.9, 104.2, 102.8, 103.0),  # trailed stop 103.0 hit
    ]
    [t] = run_trailing(rows, {0: buy()}).trades
    assert t.exit_reason == "tp1+trail"
    assert [e.price for e in t.exits] == [101.5, 103.0]
    assert t.pnl == pytest.approx(0.5 * 1.5 * 100 + 0.5 * 3.0 * 100)


def test_a_run_can_switch_trail_after_tp1_off() -> None:
    """The backtest page may change any strategy rule: with trail_after_tp1=False the same bars
    take TP2 at 103 instead of trailing."""
    rows = [
        FLAT,
        (100, 101.6, 99.9, 101.5),
        (101.5, 104.0, 101.4, 103.9),
        (103.9, 104.2, 102.8, 103.0),
    ]
    [t] = run_trailing(rows, {0: buy()}, trail_after_tp1=False).trades
    assert t.exit_reason == "tp1+tp2"


def test_trail_never_loosens_and_starts_at_break_even() -> None:
    rows = [
        FLAT,
        (100, 101.5, 99.9, 101.4),  # TP1 exactly: stop to max(100, 101.5 - 1) = 100.5
        (101.4, 101.45, 100.6, 100.7),  # lower high: the stop stays at 100.5
        (100.7, 100.8, 100.4, 100.5),  # 100.5 hit
    ]
    [t] = run_trailing(rows, {0: buy()}).trades
    assert t.exit_reason == "tp1+trail" and t.exits[-1].price == 100.5


def test_trail_for_a_sell_uses_the_ask() -> None:
    costs = CostModel(spread_normal=0.1, spread_wide=0.1, commission_per_lot=0, max_slippage=0)
    rows = [
        FLAT,
        (100, 100.1, 98.3, 98.4),  # ask low 98.4 <= TP1 98.5; stop to 98.4 + 1 = 99.4 (ask)
        (98.4, 99.35, 98.2, 99.2),  # ask high 99.45 >= 99.4: trailed out
    ]
    [t] = run_trailing(rows, {0: sell()}, costs=costs).trades
    assert t.exit_reason == "tp1+trail"
    assert t.exits[-1].price == pytest.approx(99.4)  # the ask low of the TP1 bar + 1 R


def test_without_the_flag_the_rest_still_goes_to_tp2() -> None:
    rows = [FLAT, (100, 101.6, 99.9, 101.5), (101.5, 103.2, 101.4, 103.1)]
    [t] = run(rows, {0: buy()}).trades
    assert t.exit_reason == "tp1+tp2"


def test_a_fill_that_rounds_onto_the_stop_is_skipped_not_sized() -> None:
    """S1 run 2026-12-16: a fill 0.0004 above a BUY's stop rounds onto it (SizingError)."""
    rows = [FLAT, (100.0004, 100.2, 99.8, 100)]
    res = run(rows, {0: buy(entry=100.2, sl=100.0, tps=(100.5, 101))})
    assert res.trades == [] and res.skipped == {"gap_through_stop": 1}
