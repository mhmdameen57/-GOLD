"""Asian-range liquidity sweep, then reversal ("Judas swing", liquidity/ICT school).

Hypothesis (declared before testing, docs/research/trading-schools.md): at the London open the
price often runs past an edge of the Asian range to trigger the stop orders resting beyond it,
then turns. When the edge is swept but no M15 bar *closes* beyond it, and a candle closes back
inside the range in the other direction, the move was false and price heads the other way.

SELL on the M15 bar that just closed, inside window_start..window_end (UTC), when:
  1. some bar of today's window traded above the Asian high (the sweep, up to this bar),
  2. no bar of today's window has closed above the Asian high (otherwise it is a breakout —
     london_breakout's case — not a sweep), and
  3. this bar is bearish and closes back below the Asian high.
Stop: the highest price of the sweep + sl_buffer_atr × D1 ATR(14). Targets rr1 R / rr2 R.
BUY is the mirror at the Asian low. One signal per day; same range-width filters as
london_breakout, so the two share one definition of a tradable Asian range.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register
from app.strategies.london_breakout import with_asian_range


@register
class SweepReversal(Strategy):
    name = "sweep_reversal"
    timeframe: ClassVar[Timeframe] = "M15"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("D1",)
    warmup = 96

    class Params(Strategy.Params):
        asia_start: int = 0
        asia_end: int = 6
        window_start: int = 7
        window_end: int = 10
        min_range_atr: float = 0.3
        max_range_atr: float = 1.5
        min_asia_bars: int = 16
        sl_buffer_atr: float = 0.1
        rr1: float = 1.5
        rr2: float = 3.0

    params: "SweepReversal.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        m15 = with_asian_range(frames["M15"], p.asia_start, p.asia_end)
        hours = m15.index.hour
        day = m15.index.normalize()
        in_window = pd.Series((hours >= p.window_start) & (hours < p.window_end), index=m15.index)

        def seen(cond: pd.Series) -> pd.Series:
            """True from the first bar of the day (in the window) where `cond` held, onwards."""
            return (cond & in_window).groupby(day).cummax().astype(bool)

        hi, lo = m15["asia_high"], m15["asia_low"]
        m15["swept_high"] = seen(m15["high"] > hi)
        m15["swept_low"] = seen(m15["low"] < lo)
        m15["closed_above"] = seen(m15["close"] > hi)
        m15["closed_below"] = seen(m15["close"] < lo)
        # Extremes of the sweep so far (the stop goes beyond them).
        m15["sweep_high"] = m15["high"].where(in_window).groupby(day).cummax()
        m15["sweep_low"] = m15["low"].where(in_window).groupby(day).cummin()

        sell = (
            in_window
            & m15["swept_high"]
            & ~m15["closed_above"]
            & (m15["close"] < hi)
            & (m15["close"] < m15["open"])
        )
        buy = (
            in_window
            & m15["swept_low"]
            & ~m15["closed_below"]
            & (m15["close"] > lo)
            & (m15["close"] > m15["open"])
        )
        signal = sell | buy
        m15["first_signal"] = signal & (signal.groupby(day).cumsum() == 1)
        m15["signal_dir"] = np.where(sell, -1, np.where(buy, 1, 0))

        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        d1["atr"] = atr(d1, 14)
        return attach_higher(m15, "M15", d1, "D1", ["atr"], "d1_")

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["first_signal"].fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not ctx.get("first_signal"):
            return None
        hi, lo, d1_atr = ctx.get("asia_high"), ctx.get("asia_low"), ctx.get("d1_atr")
        if (
            np.isnan(hi)
            or np.isnan(lo)
            or np.isnan(d1_atr)
            or ctx.get("asia_bars") < p.min_asia_bars
        ):
            return None
        if not p.min_range_atr * d1_atr <= hi - lo <= p.max_range_atr * d1_atr:
            return None
        close = float(ctx.get("close"))
        buffer = p.sl_buffer_atr * d1_atr
        direction: Direction
        if ctx.get("signal_dir") < 0:
            direction, stop, side = "SELL", float(ctx.get("sweep_high")) + buffer, "high"
        else:
            direction, stop, side = "BUY", float(ctx.get("sweep_low")) - buffer, "low"
        stop = round(stop, 3)
        if (direction == "BUY") != (stop < close):
            return None
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=0.62,
            reasons=(
                Reason("liquidity_sweep", {"side": side}),
                Reason("session_open", {"session": "london"}),
            ),
        )
