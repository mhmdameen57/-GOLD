"""HTF POI + sweep + IFVG + CISD: the POI rule on hand-built candles, pre-filter consistency and
causality (changing the future never changes past trades)."""

import numpy as np
import pandas as pd

from app.data.resample import resample
from app.strategies import ICTSweepIFVG
from app.strategies.ict_sweep_ifvg import _poi_flags
from tests.unit.analysis.helpers import random_walk
from tests.unit.backtest.test_round3_strategies import _check_causal_and_prefilter


def test_htf_fvg_is_usable_after_it_closes_and_dies_when_closed_through() -> None:
    h1_idx = pd.date_range("2024-07-10", periods=20, freq="1h", tz="UTC", name="time")
    h1 = pd.DataFrame(
        {"open": 2000.0, "high": 2001.0, "low": 1999.0, "close": 2000.0}, index=h1_idx
    )
    # Bullish FVG from candles 16-18: high[16] = 2001 < low[18] = 2005 → zone 2001-2005.
    h1.iloc[17] = [2001.0, 2006.0, 2000.5, 2005.5]
    h1.iloc[18] = [2005.5, 2008.0, 2005.0, 2007.0]
    m5_idx = pd.date_range(h1_idx[18], periods=36, freq="5min", tz="UTC", name="time")
    m5 = pd.DataFrame(
        {"open": 2007.0, "high": 2007.5, "low": 2006.5, "close": 2007.0}, index=m5_idx
    )
    m5.iloc[5, :] = [2006.0, 2006.2, 2004.0, 2005.8]  # inside candle 18 itself: not yet known
    m5.iloc[14, :] = [2006.0, 2006.2, 2004.0, 2005.8]  # after 19:00: touches the live zone
    m5.iloc[20, :] = [2003.0, 2003.2, 1999.0, 2000.0]  # closes below 2001: zone dies here
    m5.iloc[26, :] = [2003.0, 2003.2, 2002.0, 2002.5]  # would touch, but the zone is dead
    bull, bear = _poi_flags(m5, "M5", h1, "H1", min_atr=0.0, max_age=72, window=0)
    assert list(np.flatnonzero(bull)) == [14]  # bar 20 closes through it: dead, not a touch
    assert not bear.any()
    # B7: "reached within `window` bars" stops at the bar that kills the zone.
    bull, _ = _poi_flags(m5, "M5", h1, "H1", min_atr=0.0, max_age=72, window=12)
    assert list(np.flatnonzero(bull)) == list(range(14, 20))


def test_prefilter_and_causality() -> None:
    m5 = random_walk(288 * 100, seed=21, freq="5min")
    frames = {"M5": m5, "H1": resample(m5, "H1"), "H4": resample(m5, "H4")}
    _check_causal_and_prefilter(ICTSweepIFVG({"max_cost_r": 5.0}), frames, 288 * 70, "M5")
