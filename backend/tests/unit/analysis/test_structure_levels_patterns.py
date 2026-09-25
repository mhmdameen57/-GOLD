from itertools import pairwise

import numpy as np
import pandas as pd
import pytest

from app.analysis import patterns as pt
from app.analysis.levels import find_levels, pivot_points
from app.analysis.structure import DOWN, RANGE, UP, structure, swing_points
from tests.unit.analysis.helpers import random_walk


def frame_from_closes(closes: list[float], spread: float = 0.5) -> pd.DataFrame:
    """Bars whose high/low hug the close — lets tests draw exact zig-zags."""
    c = np.array(closes, dtype=float)
    idx = pd.date_range("2024-01-01", periods=len(c), freq="1h", tz="UTC", name="time")
    return pd.DataFrame(
        {"open": c, "high": c + spread, "low": c - spread, "close": c, "volume": 1.0}, index=idx
    )


# Zig-zags: each leg 4 bars so 5-bar fractals appear at every turn.
def zigzag(points: list[float], leg: int = 4) -> list[float]:
    out: list[float] = []
    for a, b in pairwise(points):
        out.extend(np.linspace(a, b, leg, endpoint=False).tolist())
    out.append(points[-1])
    return out


def test_swing_points_mark_turns_only() -> None:
    df = frame_from_closes(zigzag([100, 110, 104, 116, 108]))
    sw = swing_points(df)
    assert sw["swing_high"].dropna().round(1).tolist() == [110.5, 116.5]
    assert sw["swing_low"].dropna().round(1).tolist() == [103.5]


@pytest.mark.parametrize(
    ("points", "expected"),
    [
        ([100, 110, 104, 116, 108, 122, 115], UP),  # HH + HL
        ([130, 120, 126, 114, 122, 108, 116], DOWN),  # LH + LL
        ([100, 110, 104, 108, 102, 112, 103], RANGE),  # mixed
    ],
)
def test_trend_classification(points: list[float], expected: int) -> None:
    df = frame_from_closes(zigzag(points))
    assert structure(df)["trend"].iloc[-1] == expected


def test_break_of_structure_fires_once() -> None:
    # Swing high at 110 confirmed, then price rallies through it.
    df = frame_from_closes(zigzag([100, 110, 104, 120]))
    st = structure(df)
    ups = st.index[st["bos"] == UP]
    assert len(ups) == 1
    assert df.loc[ups[0], "close"] > 110.5 >= df["close"].shift(1).loc[ups[0]]


def test_structure_is_causal() -> None:
    df = random_walk(3000)
    base = structure(df)
    changed = df.copy()
    changed.iloc[2000:, :4] += 50
    pd.testing.assert_frame_equal(base.iloc[:2000], structure(changed).iloc[:2000])


def test_swing_known_only_after_confirmation() -> None:
    df = frame_from_closes(zigzag([100, 110, 104]))
    pivot_bar = int(np.argmax(df["high"].to_numpy()))
    st = structure(df)
    assert np.isnan(st["last_swing_high"].iloc[pivot_bar + 1])  # right side not closed yet
    assert st["last_swing_high"].iloc[pivot_bar + 2] == pytest.approx(110.5)


def test_pivot_points() -> None:
    p = pivot_points(high=110, low=100, close=106)
    assert p["P"] == pytest.approx(105.3333, rel=1e-4)
    assert p["R1"] == pytest.approx(2 * p["P"] - 100)
    assert p["S2"] == pytest.approx(p["P"] - 10)
    assert p["S3"] < p["S2"] < p["S1"] < p["P"] < p["R1"] < p["R2"] < p["R3"]


def test_levels_cluster_repeated_touches() -> None:
    # Three swing lows near 100 (within tolerance) and two highs near 120.
    df = frame_from_closes(zigzag([110, 100.2, 120, 99.8, 119.7, 100.1, 115]))
    levels = find_levels(df, atr_value=2.0)
    support = next(lv for lv in levels if lv.kind == "support")
    assert support.touches == 3
    assert support.price == pytest.approx(99.53, abs=0.1)
    resistance = next(lv for lv in levels if lv.kind == "resistance")
    assert resistance.touches == 2
    assert levels[0] == support  # strongest first
    assert find_levels(df, atr_value=0) == []


def _bars(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(rows), freq="1h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def test_engulfing() -> None:
    bull = _bars([(10, 10.2, 9.4, 9.5), (9.4, 10.4, 9.3, 10.3)])
    assert pt.bullish_engulfing(bull).tolist() == [False, True]
    assert not pt.bearish_engulfing(bull).any()
    bear = _bars([(9.5, 10.1, 9.4, 10.0), (10.1, 10.2, 9.3, 9.4)])
    assert pt.bearish_engulfing(bear).tolist() == [False, True]
    small = _bars([(10, 10.2, 9.4, 9.5), (9.6, 9.9, 9.5, 9.8)])  # doesn't cover
    assert not pt.bullish_engulfing(small).any()


def test_hammer_star_doji() -> None:
    df = _bars(
        [
            (10.0, 10.5, 8.0, 10.45),  # hammer
            (10.0, 12.0, 9.55, 9.6),  # shooting star
            (10.0, 10.5, 9.5, 10.01),  # doji
            (10.0, 11.0, 9.0, 10.8),  # plain bullish bar
        ]
    )
    assert pt.hammer(df).tolist() == [True, False, False, False]
    assert pt.shooting_star(df).tolist() == [False, True, False, False]
    assert pt.doji(df).tolist() == [False, False, True, False]
