"""London breakout of the Asian range (P2-T08).

Asian range = high/low of M15 bars from asia_start to asia_end (UTC). During the breakout window
(window_start..window_end UTC), the first M15 close outside the range gives the direction —
one trade per day at most. Skipped when the range is below min_range_atr or above
max_range_atr × the previous completed D1 ATR(14), or when the Asian session is incomplete.
Stop: the range midpoint. Targets: rr1 R and rr2 R.

The Asian range is in UTC hours (Tokyo keeps no summer time). The breakout window is on the
London wall clock (`window_clock="london"`, B4): London opens 08:00 local, which is 08:00 UTC in
winter and 07:00 UTC in summer, so fixed UTC hours traded a different phase of the session for
seven months a year. `window_clock="utc"` keeps the old fixed hours for comparison.
"""

from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

LONDON = "Europe/London"


def with_asian_range(m15: pd.DataFrame, asia_start: int, asia_end: int) -> pd.DataFrame:
    """M15 OHLC plus asia_high / asia_low / asia_bars of the same UTC day, known only from
    `asia_end` on (before that the session is still forming: NaN, so nothing looks ahead)."""
    out = m15[["open", "high", "low", "close"]].copy()
    hours = out.index.hour
    day = out.index.normalize()
    in_asia = (hours >= asia_start) & (hours < asia_end)
    out["asia_high"] = out["high"].where(in_asia).groupby(day).transform("max")
    out["asia_low"] = out["low"].where(in_asia).groupby(day).transform("min")
    out["asia_bars"] = pd.Series(in_asia, index=out.index).groupby(day).transform("sum")
    known = hours >= asia_end
    for col in ("asia_high", "asia_low", "asia_bars"):
        out[col] = out[col].where(known)
    return out


@register
class LondonBreakout(Strategy):
    name = "london_breakout"
    timeframe: ClassVar[Timeframe] = "M15"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("D1",)
    warmup = 96  # one day of M15 bars
    # Profit lock: +1.25 R → stop +0.5 R, +2 R → +1 R, then +0.75 R per 0.75 R more (TP1 is
    # 1.5 R). 2022-01 → 2026-10, 0.5 % risk, exits on M1: PF 1.27 / +25 % either way, max DD
    # 11.8 % → 7.9 %, 2022–23 −10.4 R → +1.8 R. Neighbours (1.1–1.4 R, 1.75–2.25 R) PF 1.26–1.28.
    # Early locks cut the winners: 0.5 R → BE PF 1.07; 50 → 0, 100 → 50 pips PF 0.92 (the stop
    # here is ~60–900 pips, median ~200, so fixed pips are 0.1–3 R).
    engine_overrides: ClassVar[dict[str, Any]] = {
        "lock_levels": ((1.25, 0.5), (2.0, 1.0)),
        "lock_trail": True,
    }

    class Params(Strategy.Params):
        asia_start: int = 0
        asia_end: int = 6
        window_start: int = 7  # hours on `window_clock`
        window_end: int = 10
        window_clock: Literal["london", "utc"] = "london"
        min_range_atr: float = 0.3
        max_range_atr: float = 1.5
        min_asia_bars: int = 16  # of 24 possible M15 bars
        rr1: float = 1.5
        rr2: float = 3.0

    params: "LondonBreakout.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        m15 = with_asian_range(frames["M15"], p.asia_start, p.asia_end)
        day = m15.index.normalize()
        clock = m15.index.tz_convert(LONDON) if p.window_clock == "london" else m15.index
        hours = clock.hour

        in_window = (hours >= p.window_start) & (hours < p.window_end)
        breaks = in_window & ((m15["close"] > m15["asia_high"]) | (m15["close"] < m15["asia_low"]))
        m15["first_break"] = breaks & (
            pd.Series(breaks, index=m15.index).groupby(day).cumsum() == 1
        )

        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        d1["atr"] = atr(d1, 14)
        return attach_higher(m15, "M15", d1, "D1", ["atr"], "d1_")

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["first_break"].fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not ctx.get("first_break"):
            return None
        hi, lo, d1_atr = ctx.get("asia_high"), ctx.get("asia_low"), ctx.get("d1_atr")
        if (
            np.isnan(hi)
            or np.isnan(lo)
            or np.isnan(d1_atr)
            or ctx.get("asia_bars") < p.min_asia_bars
        ):
            return None
        width = hi - lo
        if not p.min_range_atr * d1_atr <= width <= p.max_range_atr * d1_atr:
            return None
        close = float(ctx.get("close"))
        mid = round(float((hi + lo) / 2), 3)
        direction: Direction = "BUY" if close > hi else "SELL"
        side = "high" if direction == "BUY" else "low"
        confidence = 0.62 + (0.05 if 0.5 * d1_atr <= width <= 1.0 * d1_atr else 0.0)
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=mid,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, mid)),
            confidence=round(confidence, 3),
            reasons=(
                Reason("asian_range_break", {"side": side}),
                Reason("session_open", {"session": "london"}),
            ),
        )
