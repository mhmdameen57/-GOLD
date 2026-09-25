"""Daily trend following: channel breakout (Dow theory / time-series momentum, research step 2).

Hypothesis (docs/research/trading-schools.md): trends in gold persist for weeks, because
information is absorbed slowly and traders then herd. A close beyond the whole range of the last
`lookback` days is the start or continuation of such a trend.

BUY when the D1 bar that just closed:
  1. closes above the highest high of the previous `lookback` days (the current bar excluded,
     so nothing from the future), and
  2. closes above its EMA(`trend_ema`) — the longer trend agrees (0 disables the filter).
Stop: `sl_atr` × ATR(20) from the close. Exit, in the school's own form (the Turtle rule): no
target — the stop trails the lowest low of the last `exit_lookback` days (engine exit_mode
"trail"). With the standard fixed targets (rr1/rr2) the winners are cut short, which removes
exactly what trend following is supposed to earn (trial #1, docs/research). SELL is the mirror.

Live paper tracking (app.signals.outcomes) has no trailing exit yet: keep this strategy disabled
until it does, so live results stay comparable with the backtest.

Few trades (weeks apart) and wide stops make costs almost irrelevant, and the signals do not
depend on the London session: the aim is an edge uncorrelated with london_breakout.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.indicators import atr, ema
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register


@register
class DailyTrend(Strategy):
    name = "daily_trend"
    timeframe: ClassVar[Timeframe] = "D1"
    warmup = 120
    ttl_bars = 1  # act on the next daily open or not at all

    class Params(Strategy.Params):
        lookback: int = 20
        trend_ema: int = 100
        sl_atr: float = 2.0
        rr1: float = 2.0
        rr2: float = 4.0
        exit_lookback: int = 10

    params: "DailyTrend.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        d1["upper"] = d1["high"].rolling(p.lookback, min_periods=p.lookback).max().shift(1)
        d1["lower"] = d1["low"].rolling(p.lookback, min_periods=p.lookback).min().shift(1)
        d1["atr"] = atr(d1, 20)
        d1["trend"] = ema(d1["close"], p.trend_ema) if p.trend_ema else np.nan
        # Trailing exits (engine exit_mode="trail"): known at this bar's close, used from the next.
        d1["trail_long"] = d1["low"].rolling(p.exit_lookback, min_periods=1).min()
        d1["trail_short"] = d1["high"].rolling(p.exit_lookback, min_periods=1).max()
        return d1

    def _sides(self, f: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
        up = f["close"] > f["upper"]
        down = f["close"] < f["lower"]
        if self.params.trend_ema:
            up &= f["close"] > f["trend"]
            down &= f["close"] < f["trend"]
        return up, down

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        up, down = self._sides(features)
        mask = np.array((up | down).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        close, a = float(ctx.get("close")), ctx.get("atr")
        upper, lower = ctx.get("upper"), ctx.get("lower")
        if np.isnan(a) or np.isnan(upper) or np.isnan(lower):
            return None
        trend = ctx.get("trend") if p.trend_ema else None
        if trend is not None and np.isnan(trend):
            return None
        if close > upper and (trend is None or close > trend):
            return self._vote("BUY", close, close - p.sl_atr * a)
        if close < lower and (trend is None or close < trend):
            return self._vote("SELL", close, close + p.sl_atr * a)
        return None

    def _vote(self, direction: Direction, entry: float, stop: float) -> Vote:
        stop = round(stop, 3)
        side = "high" if direction == "BUY" else "low"
        reasons = [Reason("channel_breakout", {"days": self.params.lookback, "side": side})]
        if self.params.trend_ema:
            reasons.append(
                Reason(
                    "trend_up" if direction == "BUY" else "trend_down",
                    {"tf": f"D1 EMA{self.params.trend_ema}"},
                )
            )
        return Vote(
            direction=direction,
            entry=entry,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, entry, stop)),
            confidence=0.65,
            reasons=tuple(reasons),
        )
