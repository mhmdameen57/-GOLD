"""Time-series momentum: the signal, the volatility sizing, the signal exit, and causality."""

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.backtest.robustness import RandomDirection
from app.strategies import REGISTRY, TSMOM
from app.strategies.base import BarContext, FeatureView, Strategy

FREE = CostModel(
    spread_normal=0,
    spread_wide=0,
    commission_per_lot=0,
    max_slippage=0,
    swap_long_pct=0,
    swap_short_pct=0,
)
CONFIG = EngineConfig(initial_balance=1_000_000, risk_percent=2.0, **TSMOM.engine_overrides)


def weekdays(closes: np.ndarray, start: str = "2015-01-05 22:00") -> pd.DataFrame:
    """Daily bars stamped like ours (server midnight = 22:00 UTC in winter), Sunday…Thursday."""
    idx = pd.bdate_range(start, periods=len(closes), freq="C", weekmask="Sun Mon Tue Wed Thu")
    idx = pd.DatetimeIndex(idx + pd.Timedelta(hours=22), tz="UTC", name="time")
    opens = np.concatenate([[closes[0]], closes[:-1]])
    return pd.DataFrame(
        {
            "open": opens,
            "high": np.maximum(opens, closes) * 1.002,
            "low": np.minimum(opens, closes) * 0.998,
            "close": closes,
        },
        index=idx,
    )


def walk(n: int, seed: int, drift: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 1500 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))


def test_signal_is_the_average_sign_of_the_three_horizons() -> None:
    frame = weekdays(walk(700, seed=1))
    s = TSMOM()
    f = s.prepare({"D1": frame})
    c = frame["close"]
    i = 600
    expected = np.mean([np.sign(c.iloc[i] / c.iloc[i - h] - 1) for h in (21, 63, 252)])
    assert f["score"].iloc[i] == pytest.approx(expected)
    assert set(np.round(f["score"].dropna() * 3).unique()) <= {-3, -1, 1, 3}
    assert f["score"].iloc[:252].isna().all()  # the 12-month horizon is not known yet
    # A rebalance is flagged exactly where the signal changes.
    held = f["score"].fillna(0)
    assert (f["exit_signal"].iloc[1:] == held.ne(held.shift()).iloc[1:]).all()


def test_stop_distance_targets_the_volatility() -> None:
    frame = weekdays(walk(700, seed=2, drift=0.001))
    s = TSMOM()
    f = s.prepare({"D1": frame})
    view = FeatureView(f)
    i = next(i for i in range(300, 700) if abs(f["score"].iloc[i]) > 0)
    vote = s.evaluate(BarContext(view, i))
    assert vote is not None
    score, sigma, close = f["score"].iloc[i], f["sigma"].iloc[i], f["close"].iloc[i]
    assert vote.direction == ("BUY" if score > 0 else "SELL")
    assert vote.risk == pytest.approx(6.0 * sigma * close / abs(score), abs=2e-3)
    # notional / equity = risk% * |score| / (k * sigma): a 2 % risk at 6 sigmas is a
    # 2 * sqrt(252) / 6 = 5.3 % annual volatility target (before lot rounding).
    leverage = 0.02 * close / vote.risk
    assert leverage * sigma * np.sqrt(252) == pytest.approx(0.02 * np.sqrt(252) / 6 * abs(score))
    # The floor on the volatility caps the leverage.
    calm = TSMOM({"min_vol": 50.0}).prepare({"D1": frame})
    assert (calm["sigma"].dropna() >= 0.5 / np.sqrt(252) - 1e-12).all()


def test_signal_exit_rebalances_at_the_next_open() -> None:
    frame = weekdays(walk(900, seed=3))
    s = TSMOM()
    f = s.prepare({"D1": frame})
    res = run_backtest(s, f, FREE, CONFIG)
    assert res.trades
    flags = np.flatnonzero(f["exit_signal"].to_numpy())
    for a, b in zip(res.trades, res.trades[1:], strict=False):
        if a.exits[-1].reason != "signal":
            continue
        k = f.index.get_loc(a.exit_time)
        assert k - 1 in flags  # decided at the previous close
        assert a.exits[-1].price == pytest.approx(frame["open"].iloc[k])
        # The new signal's position opens at that same open, when the new signal is not flat.
        if f["score"].iloc[k - 1] != 0:
            assert b.entry_time == a.exit_time
            assert b.direction == ("BUY" if f["score"].iloc[k - 1] > 0 else "SELL")
    # Every entry follows the signal in force at the close before it.
    for t in res.trades:
        k = f.index.get_loc(t.entry_time)
        assert np.sign(f["score"].iloc[k - 1]) == (1 if t.direction == "BUY" else -1)


def test_signal_exit_needs_the_column() -> None:
    from app.strategies import DailyTrend

    frame = weekdays(walk(300, seed=4))
    s = DailyTrend()
    with pytest.raises(ValueError, match="exit_signal"):
        run_backtest(s, s.prepare({"D1": frame}), FREE, CONFIG)


def test_long_flat_variant_with_the_regime_filter_never_shorts() -> None:
    frame = weekdays(walk(1200, seed=5))
    s = TSMOM({"allow_short": False, "regime": "24m"})
    f = s.prepare({"D1": frame})
    c = frame["close"]
    trend = c / c.shift(504) - 1
    assert (f["score"].dropna() >= 0).all()
    assert f["score"].iloc[:504].isna().all()
    assert (f["score"][trend <= 0] == 0).all()  # no long while the 24-month return is negative
    res = run_backtest(s, f, FREE, CONFIG)
    assert all(t.direction == "BUY" for t in res.trades)


def test_weekly_rebalance_only_changes_on_the_last_session_of_the_week() -> None:
    frame = weekdays(walk(900, seed=7))
    f = TSMOM({"rebalance": "weekly"}).prepare({"D1": frame})
    changed = f.index[f["exit_signal"].to_numpy()]
    server_day = (changed.tz_convert("America/New_York") + pd.Timedelta(hours=7)).dayofweek
    assert len(changed) > 3 and (server_day == 4).all()


def test_prefilter_matches_evaluate_and_no_lookahead() -> None:
    frame = weekdays(walk(1100, seed=8))
    for params in ({}, {"allow_short": False, "regime": "12m"}, {"rebalance": "weekly"}):
        s = TSMOM(params)
        feats = s.prepare({"D1": frame})
        view, mask = FeatureView(feats), s.candidates(feats)
        for i in range(s.warmup, len(feats)):
            if not mask[i]:
                assert s.evaluate(BarContext(view, i)) is None
        # Changing the future changes nothing that was known before it.
        cut = frame.index[900]
        changed = frame.copy()
        changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.2
        other = s.prepare({"D1": changed})
        before = feats.index < cut
        pd.testing.assert_frame_equal(feats[before], other[before])
        base = run_backtest(s, feats, FREE, CONFIG)
        alt = run_backtest(s, other, FREE, CONFIG)
        done = lambda r, cut=cut: [t.to_dict() for t in r.trades if t.exit_time < cut]  # noqa: E731
        assert done(base) and done(base) == done(alt)


def test_random_direction_keeps_the_rebalance_moments() -> None:
    frame = weekdays(walk(900, seed=9))
    s = TSMOM()
    f = s.prepare({"D1": frame})
    coin = run_backtest(RandomDirection(s, seed=1), f, FREE, CONFIG)  # type: ignore[arg-type]
    # The coin only picks the side: entries still follow the strategy's own signal bars, and
    # exits still come from the strategy's rebalance moments (whatever side was taken).
    signal_bars = set(f.index[np.flatnonzero(s.candidates(f)[:-1]) + 1])
    assert coin.trades and {t.entry_time for t in coin.trades} <= signal_bars
    assert {t.direction for t in coin.trades} == {"BUY", "SELL"}
    flagged = set(f.index[np.flatnonzero(f["exit_signal"].to_numpy()[:-1]) + 1])
    assert all(t.exit_time in flagged for t in coin.trades if t.exits[-1].reason == "signal")


def test_registered_and_parameters_validated() -> None:
    assert REGISTRY["tsmom"] is TSMOM
    assert issubclass(TSMOM, Strategy)
    with pytest.raises(ValueError):
        TSMOM({"regime": "6m"})
    with pytest.raises(ValueError):
        TSMOM({"h_short": 0})


def test_study_curve_stats_and_buy_and_hold() -> None:
    from app.backtest.tsmom_study import buy_and_hold, curve_stats

    idx = pd.bdate_range("2020-01-01", periods=253, tz="UTC")
    grow = pd.Series(100 * 1.1 ** (np.arange(253) / 252), index=idx)
    st = curve_stats(grow)
    assert st["cagr_pct"] == pytest.approx(10.0, abs=0.1)
    assert st["max_drawdown_pct"] == 0
    bh = buy_and_hold(grow, idx[0], idx[-1] + pd.Timedelta(days=1), swap_pct=7.0)
    # The CFD pays 7 % a year of its notional: about 7 points a year less than spot.
    assert bh["spot"]["cagr_pct"] - bh["cfd_with_swap"]["cagr_pct"] == pytest.approx(7.3, abs=0.5)
