"""New York open breakout on M5 (liquidity-inflow momentum, research round 3).

Hypothesis (declared before testing): the one edge found so far is momentum when a session's
money arrives (london_breakout). The US cash open (09:30 New York) is the day's other large
inflow into gold (futures, ETFs, US desks). The first half hour sets a range; a close outside
it afterwards starts a move that continues — the same mechanism, a different session.

On the M5 bar that just closed, between range_end and window_end (New York time):
  1. the opening range = high/low of the M5 bars from range_start to range_end (NY time, so
     US daylight saving is handled), known only once range_end has passed,
  2. the first M5 close outside it gives the direction — one trade per day,
  3. skipped when the range is narrower than min_range_atr or wider than max_range_atr × the
     previous completed D1 ATR(14).
Stop: the range midpoint. Targets rr1 R / rr2 R (engine's standard partial exits).
Small stops by design (a 30-minute range): the strategy most likely to suit a small account.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

NEW_YORK = "America/New_York"


def _minutes(hhmm: int) -> int:
    return (hhmm // 100) * 60 + hhmm % 100


@register
class NYOpenBreakout(Strategy):
    name = "ny_open_breakout"
    timeframe: ClassVar[Timeframe] = "M5"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("D1",)
    warmup = 288  # one day of M5 bars
    ttl_bars = 2

    class Params(Strategy.Params):
        range_start: int = 930  # HHMM New York
        range_end: int = 1000
        window_end: int = 1200
        min_range_atr: float = 0.1
        max_range_atr: float = 0.8
        min_range_bars: int = 5  # of 6 possible M5 bars
        rr1: float = 1.5
        rr2: float = 3.0

    params: "NYOpenBreakout.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        m5 = frames["M5"][["open", "high", "low", "close"]].copy()
        local = m5.index.tz_convert(NEW_YORK)
        minute = local.hour * 60 + local.minute  # bar start, NY wall clock
        day = pd.Series(local.date, index=m5.index)
        start, end, stop = _minutes(p.range_start), _minutes(p.range_end), _minutes(p.window_end)

        in_range = pd.Series((minute >= start) & (minute < end), index=m5.index)
        m5["or_high"] = m5["high"].where(in_range).groupby(day).transform("max")
        m5["or_low"] = m5["low"].where(in_range).groupby(day).transform("min")
        m5["or_bars"] = in_range.groupby(day).transform("sum")
        known = minute >= end  # the range is final once its last bar has closed
        for col in ("or_high", "or_low", "or_bars"):
            m5[col] = m5[col].where(known)

        in_window = (minute >= end) & (minute < stop)
        breaks = pd.Series(
            in_window & ((m5["close"] > m5["or_high"]) | (m5["close"] < m5["or_low"])),
            index=m5.index,
        )
        m5["first_break"] = breaks & (breaks.groupby(day).cumsum() == 1)

        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        d1["atr"] = atr(d1, 14)
        return attach_higher(m5, "M5", d1, "D1", ["atr"], "d1_")

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["first_break"].fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not ctx.get("first_break"):
            return None
        hi, lo, a = ctx.get("or_high"), ctx.get("or_low"), ctx.get("d1_atr")
        if np.isnan(hi) or np.isnan(lo) or np.isnan(a) or ctx.get("or_bars") < p.min_range_bars:
            return None
        if not p.min_range_atr * a <= hi - lo <= p.max_range_atr * a:
            return None
        close = float(ctx.get("close"))
        mid = round(float((hi + lo) / 2), 3)
        direction: Direction = "BUY" if close > hi else "SELL"
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=mid,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, mid)),
            confidence=0.62,
            reasons=(
                Reason("opening_range_break", {"side": "high" if direction == "BUY" else "low"}),
                Reason("session_open", {"session": "new_york"}),
            ),
        )
