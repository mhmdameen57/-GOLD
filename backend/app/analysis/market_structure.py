"""Market structure without lookahead: ATR zigzag swings, trend state, support/resistance zones.

swings   ATR zigzag. While an up-leg runs, its highest high is the candidate swing high; it is
         confirmed on the first bar whose low falls `swing_atr` x ATR below it (so it becomes known
         only then), and a down-leg starts. Mirror for lows. Unlike fixed 5-bar fractals, small
         wiggles inside a leg never count as swings, and every swing is at least one threshold
         away from its neighbours.
trend    per bar, from swings confirmed by then:
           up        last high > previous high AND last low > previous low, and the close is
                     still above the last swing low (the structure is intact)
           down      mirror: lower high, lower low, close below the last swing high
           sideways  anything else (mixed swings, or the last swing on the trend side broken)
zones    every confirmed swing joins the zone whose centre is within `zone_atr` x ATR, else
         starts one. A zone has a centre (mean of its swings), a half-width, touches (swing
         count), highs/lows counts and the bar of its last touch. A zone older than `max_age`
         bars since its last touch is dropped. Broken zones are kept: support that breaks becomes
         resistance (role is decided by where price is, not by how the zone was born).
"""

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.indicators import atr as atr_indicator

UP, DOWN, SIDEWAYS = 1, -1, 0
TREND_NAMES = {UP: "up", DOWN: "down", SIDEWAYS: "sideways"}


@dataclass(frozen=True)
class Swing:
    bar: int  # the pivot bar
    confirmed: int  # the bar at whose close it became known
    price: float
    kind: str  # "high" | "low"


@dataclass
class Zone:
    centre: float
    half_width: float
    touches: int
    highs: int
    lows: int
    first_bar: int
    last_bar: int  # last touching swing (pivot bar)
    last_confirmed: int
    prices: list[float] = field(default_factory=list)

    def add(self, s: Swing, half_width: float) -> None:
        self.prices.append(s.price)
        self.centre = float(np.mean(self.prices))
        spread = (max(self.prices) - min(self.prices)) / 2
        self.half_width = max(half_width, spread)
        self.touches += 1
        self.highs += s.kind == "high"
        self.lows += s.kind == "low"
        self.last_bar, self.last_confirmed = s.bar, s.confirmed

    @property
    def top(self) -> float:
        return self.centre + self.half_width

    @property
    def bottom(self) -> float:
        return self.centre - self.half_width


def zigzag(df: pd.DataFrame, swing_atr: float = 1.5, atr_period: int = 14) -> list[Swing]:
    high, low = df["high"].to_numpy(dtype=float), df["low"].to_numpy(dtype=float)
    a = atr_indicator(df, atr_period).to_numpy(dtype=float)
    swings: list[Swing] = []
    direction = 0  # 0 unknown, 1 up-leg (tracking a high), -1 down-leg (tracking a low)
    hi_i = lo_i = 0
    for t in range(len(df)):
        th = swing_atr * a[t]
        if np.isnan(th):
            hi_i = t if high[t] >= high[hi_i] else hi_i
            lo_i = t if low[t] <= low[lo_i] else lo_i
            continue
        if direction >= 0 and high[t] >= high[hi_i]:
            hi_i = t
        if direction <= 0 and low[t] <= low[lo_i]:
            lo_i = t
        if direction >= 0 and low[t] <= high[hi_i] - th and hi_i < t:
            swings.append(Swing(hi_i, t, float(high[hi_i]), "high"))
            direction, lo_i = -1, t
        elif direction <= 0 and high[t] >= low[lo_i] + th and lo_i < t:
            swings.append(Swing(lo_i, t, float(low[lo_i]), "low"))
            direction, hi_i = 1, t
    return swings


def analyze_structure(
    df: pd.DataFrame,
    *,
    swing_atr: float = 1.5,
    zone_atr: float = 0.3,
    max_age: int = 500,
    min_touches: int = 2,
) -> pd.DataFrame:
    """Per-bar causal columns: trend, last swings, nearest support/resistance zone."""
    n = len(df)
    close = df["close"].to_numpy(dtype=float)
    a = atr_indicator(df, 14).to_numpy(dtype=float)
    swings = zigzag(df, swing_atr)
    by_confirm: dict[int, list[Swing]] = {}
    for s in swings:
        by_confirm.setdefault(s.confirmed, []).append(s)

    cols: dict[str, Any] = {
        k: np.full(n, np.nan)
        for k in (
            "last_high",
            "prev_high",
            "last_low",
            "prev_low",
            "sup_top",
            "sup_bottom",
            "sup_touches",
            "res_top",
            "res_bottom",
            "res_touches",
        )
    }
    trend = np.zeros(n, dtype=np.int8)
    highs: list[float] = []
    lows: list[float] = []
    zones: list[Zone] = []
    for t in range(n):
        for s in by_confirm.get(t, []):
            (highs if s.kind == "high" else lows).append(s.price)
            half = zone_atr * (a[t] if not np.isnan(a[t]) else 0.0)
            near = [z for z in zones if abs(z.centre - s.price) <= max(half, z.half_width)]
            if near:
                min(near, key=lambda z: abs(z.centre - s.price)).add(s, half)
            else:
                z = Zone(s.price, half, 0, 0, 0, s.bar, s.bar, t)
                z.add(s, half)
                zones.append(z)
        zones = [z for z in zones if t - z.last_bar <= max_age]
        if len(highs) >= 1:
            cols["last_high"][t] = highs[-1]
        if len(highs) >= 2:
            cols["prev_high"][t] = highs[-2]
        if len(lows) >= 1:
            cols["last_low"][t] = lows[-1]
        if len(lows) >= 2:
            cols["prev_low"][t] = lows[-2]
        if len(highs) >= 2 and len(lows) >= 2:
            if highs[-1] > highs[-2] and lows[-1] > lows[-2] and close[t] > lows[-1]:
                trend[t] = UP
            elif highs[-1] < highs[-2] and lows[-1] < lows[-2] and close[t] < highs[-1]:
                trend[t] = DOWN
        # Nearest qualifying zones: support = highest zone centre below the close; resistance
        # = lowest centre above it. A zone price is inside counts for both sides' edges.
        c = close[t]
        sup = res = None
        for z in zones:
            if z.touches < min_touches:
                continue
            if z.centre <= c and (sup is None or z.centre > sup.centre):
                sup = z
            if z.centre > c and (res is None or z.centre < res.centre):
                res = z
        if sup is not None:
            cols["sup_top"][t], cols["sup_bottom"][t] = sup.top, sup.bottom
            cols["sup_touches"][t] = sup.touches
        if res is not None:
            cols["res_top"][t], cols["res_bottom"][t] = res.top, res.bottom
            cols["res_touches"][t] = res.touches
    out = pd.DataFrame(cols, index=df.index)
    out["trend"] = trend
    return out


def snapshot(
    df: pd.DataFrame,
    *,
    swing_atr: float = 1.5,
    zone_atr: float = 0.3,
    max_age: int = 500,
    min_touches: int = 2,
    max_zones: int = 8,
) -> dict[str, Any]:
    """The structure as of the last bar, for the chart: swings, zones, trend."""
    swings = zigzag(df, swing_atr)
    feats = analyze_structure(
        df, swing_atr=swing_atr, zone_atr=zone_atr, max_age=max_age, min_touches=min_touches
    )
    a = atr_indicator(df, 14).to_numpy(dtype=float)
    n = len(df)
    zones: list[Zone] = []
    for s in swings:
        half = zone_atr * (a[s.confirmed] if not np.isnan(a[s.confirmed]) else 0.0)
        near = [z for z in zones if abs(z.centre - s.price) <= max(half, z.half_width)]
        if near:
            min(near, key=lambda z: abs(z.centre - s.price)).add(s, half)
        else:
            z = Zone(s.price, half, 0, 0, 0, s.bar, s.bar, s.confirmed)
            z.add(s, half)
            zones.append(z)
    close = float(df["close"].iloc[-1])
    live = [z for z in zones if n - 1 - z.last_bar <= max_age and z.touches >= min_touches]
    live.sort(key=lambda z: abs(z.centre - close))
    times = df.index
    labelled = []
    last: dict[str, float] = {}
    for s in swings:  # HH/LH for highs, HL/LL for lows, against the previous swing of that kind
        prev = last.get(s.kind)
        label = None
        if prev is not None:
            up = s.price > prev
            label = ("HH" if up else "LH") if s.kind == "high" else ("HL" if up else "LL")
        last[s.kind] = s.price
        labelled.append(
            {
                "time": times[s.bar].isoformat(),
                "price": round(s.price, 3),
                "kind": s.kind,
                "label": label,
            }
        )
    return {
        "trend": TREND_NAMES[int(feats["trend"].iloc[-1])] if n else "sideways",
        "swings": labelled,
        "zones": [
            {
                "centre": round(z.centre, 3),
                "top": round(z.top, 3),
                "bottom": round(z.bottom, 3),
                "touches": z.touches,
                "kind": "support" if z.centre <= close else "resistance",
                "first_touch": times[z.first_bar].isoformat(),
                "last_touch": times[z.last_bar].isoformat(),
            }
            for z in live[:max_zones]
        ],
    }
