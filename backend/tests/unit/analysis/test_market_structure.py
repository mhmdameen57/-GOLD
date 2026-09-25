"""ATR zigzag, trend states and zones (app.analysis.market_structure); the bounce strategy's
pre-filter and causality."""

from itertools import pairwise

import numpy as np
import pandas as pd

from app.analysis.market_structure import DOWN, SIDEWAYS, UP, analyze_structure, snapshot, zigzag
from app.strategies import StructureBounce
from tests.unit.analysis.helpers import random_walk
from tests.unit.backtest.test_round3_strategies import _check_causal_and_prefilter


def path(points: list[float], steps: int = 10) -> pd.DataFrame:
    """Candles walking linearly through `points` (each leg `steps` bars, 1-dollar bars)."""
    closes = np.concatenate(
        [np.linspace(a, b, steps, endpoint=False) for a, b in pairwise(points)]
        + [np.array([points[-1]])]
    )
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="1h", tz="UTC", name="time")
    return pd.DataFrame(
        {"open": closes, "high": closes + 0.5, "low": closes - 0.5, "close": closes}, index=idx
    )


def test_zigzag_finds_the_legs_and_confirms_them_later() -> None:
    df = path([100, 120, 110, 130, 118, 140], steps=20)
    swings = zigzag(df, swing_atr=3.0)
    assert [(s.kind, round(s.price)) for s in swings] == [
        ("low", 100),  # the start of the data, confirmed once price rose one threshold
        ("high", 120),
        ("low", 110),
        ("high", 130),
        ("low", 118),
    ]
    assert all(s.confirmed > s.bar for s in swings)


def test_trend_up_down_and_sideways() -> None:
    up = analyze_structure(path([100, 120, 110, 130, 118, 140], 20), swing_atr=3.0)
    assert up["trend"].iloc[-1] == UP
    down = analyze_structure(path([140, 118, 130, 110, 120, 100], 20), swing_atr=3.0)
    assert down["trend"].iloc[-1] == DOWN
    flat = analyze_structure(path([100, 120, 101, 119, 100, 120, 102], 20), swing_atr=3.0)
    assert flat["trend"].iloc[-1] == SIDEWAYS


def test_range_builds_support_and_resistance_zones() -> None:
    df = path([100, 120, 101, 119, 100, 120, 101, 110], 20)
    st = analyze_structure(df, swing_atr=3.0, zone_atr=1.0, min_touches=2)
    last = st.iloc[-1]
    assert 99 <= (last["sup_bottom"] + last["sup_top"]) / 2 <= 102
    assert last["sup_bottom"] < 100 < last["sup_top"]
    assert last["sup_touches"] >= 2 and last["res_touches"] >= 2
    assert 118 <= (last["res_bottom"] + last["res_top"]) / 2 <= 121
    snap = snapshot(df, swing_atr=3.0, zone_atr=1.0)
    assert {z["kind"] for z in snap["zones"]} == {"support", "resistance"}
    assert [w["kind"] for w in snap["swings"][:3]] == ["low", "high", "low"]


def test_structure_bounce_prefilter_and_causality() -> None:
    h1 = random_walk(24 * 400, seed=31, freq="1h")
    _check_causal_and_prefilter(
        StructureBounce({"max_cost_r": 5.0, "check_room": False}),
        {"H1": h1},
        24 * 300,
        "H1",
    )
