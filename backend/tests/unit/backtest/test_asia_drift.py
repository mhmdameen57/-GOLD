"""asia_drift: the entry hour on the server clock in winter and summer, the vote, the time stop
that ends the trade at the London open, the D1 trend filter, the pre-filter, causality, and the
same exit rules for the paper follow-up."""

import itertools
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig, run_backtest
from app.data.resample import resample
from app.signals.outcomes import OutcomeState
from app.signals.tracking import fix_exit_rules
from app.strategies import AsiaDrift
from app.strategies.base import BarContext, FeatureView, Vote
from tests.unit.analysis.helpers import random_walk

FREE = CostModel(
    spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0, swap_long_pct=0
)
RULES = replace(EngineConfig(risk_percent=0.5), **AsiaDrift.engine_overrides)


def _flat_h1(start: str, end: str) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="1h", tz="UTC", name="time")
    return pd.DataFrame(
        {"open": 2000.0, "high": 2001.0, "low": 1999.0, "close": 2000.0, "volume": 1.0}, index=idx
    )


def _votes(s: AsiaDrift, frames: dict[str, pd.DataFrame]) -> list[tuple[pd.Timestamp, Vote]]:
    feats = s.prepare(frames)  # type: ignore[arg-type]
    view = FeatureView(feats)
    return [
        (feats.index[i], v)
        for i in np.flatnonzero(s.candidates(feats))
        if (v := s.evaluate(BarContext(view, int(i)))) is not None
    ]


@pytest.mark.parametrize(
    ("day", "signal_bar_utc"),
    [
        # Winter: server = UTC+2, so the 03:00 server bar starts 01:00 UTC (fill 02:00 UTC).
        ("2024-01-10", "2024-01-10 01:00"),
        # Summer: server = UTC+3, so it starts 00:00 UTC (fill 01:00 UTC, still outside the
        # wide-spread hours 21:00-00:59 UTC).
        ("2024-07-10", "2024-07-10 00:00"),
    ],
)
def test_signal_bar_is_the_hour_before_04_server(day: str, signal_bar_utc: str) -> None:
    start = pd.Timestamp(day) - pd.Timedelta(days=5)
    h1 = _flat_h1(str(start), f"{day} 12:00")
    got = [t for t, _ in _votes(AsiaDrift(), {"H1": h1, "D1": resample(h1, "D1")})]
    assert pd.Timestamp(signal_bar_utc, tz="UTC") in got
    assert all(t.date() <= pd.Timestamp(day).date() for t in got)
    # One a day: every vote is 24 hours from the next.
    assert all(b - a == pd.Timedelta(days=1) for a, b in itertools.pairwise(got))


def test_vote_buys_with_an_atr_stop_and_a_single_cap_target() -> None:
    h1 = _flat_h1("2024-01-01", "2024-01-10 12:00")  # true range 2.0 every bar: ATR 2.0
    (_, vote), *_ = _votes(AsiaDrift(), {"H1": h1, "D1": resample(h1, "D1")})
    assert vote.direction == "BUY"
    assert vote.entry == 2000.0
    assert vote.stop_loss == 1996.0  # 2 x ATR 2.0
    assert vote.take_profits == (2012.0,)  # 3 R cap
    assert [r.code for r in vote.reasons] == ["asia_drift"]


def test_the_time_stop_closes_at_the_london_open() -> None:
    h1 = _flat_h1("2024-01-01", "2024-01-12 23:00")
    s = AsiaDrift()
    res = run_backtest(s, s.prepare({"H1": h1, "D1": resample(h1, "D1")}), FREE, RULES)
    assert res.trades
    for t in res.trades:
        assert t.entry_time - t.signal_time == pd.Timedelta(hours=1)
        assert t.exit_reason == "time"
        # Filled at the open of the 02:00 UTC bar (winter), closed at the close of the 07:00
        # UTC bar, i.e. at 08:00 UTC = 08:00 London: six bars held, no overnight rollover.
        assert t.entry_time.hour == 2
        assert t.exit_time - t.entry_time == pd.Timedelta(hours=5)
        assert t.swap == 0


@pytest.mark.parametrize(("drift", "expect_votes"), [(+1.0, True), (-1.0, False)])
def test_trend_filter_uses_the_previous_completed_day(drift: float, expect_votes: bool) -> None:
    idx = pd.date_range("2023-01-01", "2024-03-01", freq="1h", tz="UTC", name="time")
    close = 2000.0 + drift * np.arange(len(idx)) * 0.01
    h1 = pd.DataFrame(
        {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1.0},
        index=idx,
    )
    frames = {"H1": h1, "D1": resample(h1, "D1")}
    got = _votes(AsiaDrift({"trend_filter": True}), frames)
    assert bool(got) is expect_votes
    if got:
        assert [r.code for r in got[0][1].reasons] == ["asia_drift", "long_trend"]
        # 200 D1 bars completed before the signal bar closes are needed first, and the first
        # vote comes as soon as there are (the average is known from that day's close on).
        d1 = frames["D1"]
        signal_close = got[0][0] + pd.Timedelta(hours=1)
        completed = int((d1.index + pd.Timedelta(days=1) <= signal_close).sum())
        assert completed == 200


def test_prefilter_and_causality() -> None:
    h1 = random_walk(24 * 400, seed=21)
    frames = {"H1": h1, "D1": resample(h1, "D1")}
    for params in ({}, {"trend_filter": True, "trend_days": 50}):
        s = AsiaDrift(params)
        feats = s.prepare(frames)  # type: ignore[arg-type]
        view, mask = FeatureView(feats), s.candidates(feats)
        assert mask.sum() > 100
        for i in range(s.warmup, len(feats)):
            if not mask[i]:
                assert s.evaluate(BarContext(view, i)) is None
        cut = h1.index[24 * 300]
        base = run_backtest(s, feats, FREE, RULES)
        changed = h1.copy()
        changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.03
        other_frames = {"H1": changed, "D1": resample(changed, "D1")}
        other = run_backtest(s, s.prepare(other_frames), FREE, RULES)  # type: ignore[arg-type]

        def before(r: BacktestResult, cut: pd.Timestamp = cut) -> list[dict[str, object]]:
            return [t.to_dict() for t in r.trades if t.exit_time + pd.Timedelta(days=1) <= cut]

        assert before(base) and before(base) == before(other)


def test_paper_follow_up_uses_the_same_six_hour_time_stop() -> None:
    state = OutcomeState()
    fix_exit_rules(state, "asia_drift")
    assert state.time_stop_minutes == 360
    assert state.trail is False
