"""RSI divergence reversal on H4 (P3-T16; the plan restricts it to H4/D1).

Bullish: the latest confirmed swing low is LOWER than the previous one, but RSI at that low is
HIGHER than RSI at the previous low, and RSI at the new low is below `rsi_oversold`. The signal
fires on the bar that confirms the new swing (the pivot plus `right` bars — no lookahead), if that
bar closes bullish. Stop: below the swing low − sl_buffer_atr × ATR. Bearish is the mirror.
The two swings must be `min_gap`…`max_gap` bars apart.
"""

from itertools import pairwise
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.indicators import atr, rsi
from app.analysis.structure import swing_points
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

RIGHT = 2  # bars after a pivot before it is confirmed


@register
class RSIDivergence(Strategy):
    name = "rsi_divergence"
    timeframe: ClassVar[Timeframe] = "H4"
    warmup = 60
    ttl_bars = 2

    class Params(Strategy.Params):
        rsi_oversold: float = 40.0
        rsi_overbought: float = 60.0
        min_gap: int = 5
        max_gap: int = 40
        sl_buffer_atr: float = 0.3
        max_sl_atr: float = 4.0

    params: "RSIDivergence.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        h4 = frames["H4"][["open", "high", "low", "close"]].copy()
        h4["rsi"] = rsi(h4["close"], 14)
        h4["atr"] = atr(h4, 14)
        sw = swing_points(h4, left=2, right=RIGHT)
        n = len(h4)
        bull = np.zeros(n, dtype=bool)
        bear = np.zeros(n, dtype=bool)
        pivot_price = np.full(n, np.nan)
        rsi_vals = h4["rsi"].to_numpy()

        for col, out, low_side in (("swing_low", bull, True), ("swing_high", bear, False)):
            idx = np.flatnonzero(sw[col].notna().to_numpy())
            price = sw[col].to_numpy()
            for prev, cur in pairwise(idx):
                gap = cur - prev
                confirm = cur + RIGHT
                if confirm >= n or not (p.min_gap <= gap <= p.max_gap):
                    continue
                r0, r1 = rsi_vals[prev], rsi_vals[cur]
                if np.isnan(r0) or np.isnan(r1):
                    continue
                if low_side:
                    div = price[cur] < price[prev] and r1 > r0 and r1 < p.rsi_oversold
                else:
                    div = price[cur] > price[prev] and r1 < r0 and r1 > p.rsi_overbought
                if div:
                    out[confirm] = True
                    pivot_price[confirm] = price[cur]
        h4["bull_div"], h4["bear_div"], h4["pivot"] = bull, bear, pivot_price
        return h4

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        f = features
        mask = np.array(
            (
                (f["bull_div"] & (f["close"] > f["open"]))
                | (f["bear_div"] & (f["close"] < f["open"]))
            ).to_numpy(dtype=bool)
        )
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        a, close, pivot = ctx.get("atr"), float(ctx.get("close")), ctx.get("pivot")
        if np.isnan(a) or np.isnan(pivot):
            return None
        if ctx.get("bull_div") and close > ctx.get("open"):
            return self._vote("BUY", close, pivot - p.sl_buffer_atr * a, a)
        if ctx.get("bear_div") and close < ctx.get("open"):
            return self._vote("SELL", close, pivot + p.sl_buffer_atr * a, a)
        return None

    def _vote(self, direction: Direction, entry: float, stop: float, a: float) -> Vote | None:
        stop = round(float(stop), 3)
        if abs(entry - stop) > self.params.max_sl_atr * a or (direction == "BUY") != (stop < entry):
            return None
        return Vote(
            direction=direction,
            entry=entry,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, entry, stop)),
            confidence=0.62,
            reasons=(
                Reason(
                    "rsi_divergence",
                    {"side": "bullish" if direction == "BUY" else "bearish", "tf": "H4"},
                ),
            ),
        )
