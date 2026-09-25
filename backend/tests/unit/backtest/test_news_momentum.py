"""News momentum: acts only on the bar starting at a release, in the direction of a strong
enough reaction; nothing without events; works through the live engine path too."""

import numpy as np
import pandas as pd
import pytest

from app.data.events import EVENTS_KEY
from app.signals.engine import _vote_on_bar
from app.strategies import NewsMomentum
from app.strategies.base import BarContext, FeatureView

RELEASE = pd.Timestamp("2024-03-12 12:30", tz="UTC")  # CPI, 08:30 New York (DST)


def frames(reaction: tuple[float, float, float, float], events: list[tuple[pd.Timestamp, str]]):  # type: ignore[no-untyped-def]
    idx = pd.date_range(
        RELEASE - pd.Timedelta(days=2),
        RELEASE + pd.Timedelta(hours=3),
        freq="15min",
        tz="UTC",
        name="time",
    )
    m15 = pd.DataFrame({"open": 2000.0, "high": 2000.5, "low": 1999.5, "close": 2000.0}, index=idx)
    m15.loc[RELEASE, ["open", "high", "low", "close"]] = reaction
    d1_idx = pd.date_range(
        RELEASE.normalize() - pd.Timedelta(days=40), periods=40, freq="1D", tz="UTC", name="time"
    )
    d1 = pd.DataFrame(
        {"open": 2000.0, "high": 2010.0, "low": 1990.0, "close": 2000.0}, index=d1_idx
    )  # ATR 20
    ev = pd.DataFrame(
        {"kind": [k for _, k in events]},
        index=pd.DatetimeIndex([t for t, _ in events], name="time"),
    )
    return {"M15": m15, "D1": d1, EVENTS_KEY: ev}


def vote_at(strategy: NewsMomentum, f: dict, at: pd.Timestamp):  # type: ignore[no-untyped-def, type-arg]
    feats = strategy.prepare(f)
    return feats, strategy.evaluate(BarContext(FeatureView(feats), feats.index.get_loc(at)))


def test_strong_bullish_reaction_to_cpi_buys_with_stop_below_the_bar() -> None:
    feats, v = vote_at(
        NewsMomentum(), frames((2000.0, 2009.0, 1998.0, 2008.0), [(RELEASE, "cpi")]), RELEASE
    )
    assert v is not None and v.direction == "BUY" and v.entry == 2008.0
    atr = feats.loc[RELEASE, "d1_atr"]
    assert v.stop_loss == pytest.approx(1998.0 - 0.1 * atr, abs=1e-3)
    assert v.take_profits[0] == pytest.approx(v.entry + 1.5 * v.risk, abs=1e-3)
    assert v.reasons[0].code == "news_momentum" and v.reasons[0].params == {"event": "CPI"}


def test_bearish_reaction_sells_and_a_small_one_is_ignored() -> None:
    _, sell = vote_at(
        NewsMomentum(), frames((2000.0, 2001.0, 1990.0, 1991.0), [(RELEASE, "fomc")]), RELEASE
    )
    assert sell is not None and sell.direction == "SELL"
    _, small = vote_at(
        NewsMomentum(), frames((2000.0, 2001.5, 1999.0, 2001.0), [(RELEASE, "cpi")]), RELEASE
    )
    assert small is None  # body 1.0 < 0.1 × ATR(≈20)


def test_only_release_bars_and_chosen_kinds_are_candidates() -> None:
    f = frames(
        (2000.0, 2009.0, 1998.0, 2008.0),
        [(RELEASE, "cpi"), (RELEASE + pd.Timedelta(minutes=5), "nfp")],
    )
    s = NewsMomentum()
    mask = s.candidates(s.prepare(f))
    assert mask.sum() == 1  # the 12:35 "event" is not a bar start: ignored
    assert (
        NewsMomentum({"kinds": "fomc"}).candidates(NewsMomentum({"kinds": "fomc"}).prepare(f)).sum()
        == 0
    )
    no_events = {k: v for k, v in f.items() if k != EVENTS_KEY}
    assert s.candidates(s.prepare(no_events)).sum() == 0


def test_live_engine_path_sees_the_events_frame() -> None:
    f = frames((2000.0, 2009.0, 1998.0, 2008.0), [(RELEASE, "cpi")])
    f["M15"] = f["M15"].loc[:RELEASE]  # the live frame ends at the bar that just closed
    v = _vote_on_bar(NewsMomentum(), f, RELEASE)
    assert v is not None and v.direction == "BUY"
    assert np.isclose(v.entry, 2008.0)
