"""Asian-session drift: one long a day through the Asian hours, closed at the London open
(docs/research/strategy-proposal-2026-12.md §2, pre-registered in docs/research/experiments.jsonl
before any run on real data).

Hypothesis (declared before testing): gold's returns over the night / Asian hours are positive
on average, and weaker or negative over the US day (Blose & Gondhalekar 2014 on COMEX 1985-2012,
the same authors 2018 on other gold markets; docs/research/top-10-strategies-2026-12.md #3). The
effect is small, close to the cost of a trade: the backtest has to show it survives our costs.

Rules, on the H1 bar that just closed:
  1. the bar opened at `entry_hour - 1` on the server clock (New York + 7 h), so the order fills
     at the open of the `entry_hour` bar: 04:00 server = 21:00 New York, four hours after the
     daily rollover and outside the wide-spread hours (21:00-00:59 UTC) in summer and in winter,
  2. buy only — the rules decide, never a model: the AI committee may only veto (shadow first),
  3. stop `stop_atr` x ATR(`atr_period`) of H1 under the entry: account protection and the
     definition of R, not the planned exit,
  4. one target at `rr1` R, far enough that it is rarely reached in the hold (a cap, not the
     plan), so the order carries a take-profit at the broker,
  5. time stop after 6 H1 bars (engine_overrides): 04:00 → 10:00 server = 08:00 London, the
     London open, while the US and UK clocks agree; in the few weeks a year they do not (March,
     late October) it closes an hour before the London open. The same time stop runs in the
     backtest, the paper follow-up and the live monitor,
  6. `trend_filter` (variant A2): only when the previous completed D1 close is above its
     `trend_days`-day simple average (the long-trend filter, research #2).

No overnight financing: the trade opens after the 17:00 New York rollover and closes before the
next one. The live news filter (FILTER_NEWS) applies as for every strategy; the backtest has no
news filter.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import Field

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.data.market_hours import to_server_wall
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

HOLD_BARS = 6  # H1 bars from the fill to the London open (see the module docstring, rule 5)


@register
class AsiaDrift(Strategy):
    name = "asia_drift"
    timeframe: ClassVar[Timeframe] = "H1"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("D1",)
    warmup = 48  # two days of H1 bars (ATR); the D1 average waits for its own history
    ttl_bars = 1  # act at this hour's open or not at all
    max_open_signals = 1
    engine_overrides: ClassVar[dict[str, Any]] = {
        "exit_mode": "tp1",
        "time_stop_bars": HOLD_BARS,
    }

    class Params(Strategy.Params):
        entry_hour: int = Field(4, ge=1, le=23)  # server clock hour of the fill
        atr_period: int = Field(14, ge=2)
        stop_atr: float = Field(2.0, gt=0)
        rr1: float = Field(3.0, gt=0)  # the cap target, in R
        trend_filter: bool = False
        trend_days: int = Field(200, ge=2)

    params: "AsiaDrift.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        h1 = frames["H1"][["open", "high", "low", "close"]].copy()
        h1["atr"] = atr(h1, p.atr_period)
        server = to_server_wall(pd.DatetimeIndex(h1.index))
        # The bar before the entry hour: its close is the moment to buy.
        h1["entry_bar"] = server.hour == (p.entry_hour - 1)

        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        average = d1["close"].rolling(p.trend_days, min_periods=p.trend_days).mean()
        d1["above_trend"] = (d1["close"] > average).astype(float).where(average.notna())
        # Only completed D1 bars: attach_higher matches each H1 bar's close with D1 closes.
        return attach_higher(h1, "H1", d1, "D1", ["above_trend"], "d1_")

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["entry_bar"].to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not ctx.get("entry_bar"):
            return None
        a = ctx.get("atr")
        if np.isnan(a) or a <= 0:
            return None
        reasons = [Reason("asia_drift", {})]
        if p.trend_filter:
            above = ctx.get("d1_above_trend")
            if np.isnan(above) or above < 0.5:
                return None
            reasons.append(Reason("long_trend", {"days": p.trend_days}))
        close = float(ctx.get("close"))
        stop = round(close - p.stop_atr * float(a), 3)
        direction: Direction = "BUY"
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=self.targets(direction, close, stop),
            confidence=0.6,
            reasons=tuple(reasons),
        )

    def targets(self, direction: Direction, entry: float, stop: float) -> tuple[float, ...]:
        """One target, the cap: the trade is planned to end at the time stop."""
        risk = abs(entry - stop)
        sign = 1 if direction == "BUY" else -1
        return (round(entry + sign * self.params.rr1 * risk, 3),)
