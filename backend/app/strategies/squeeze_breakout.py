"""Volatility squeeze breakout on M15 (research round 3).

Hypothesis (declared before testing): volatility clusters — quiet periods are followed by
expansions, and gold's expansions tend to run (the momentum found at the session opens). When
the Bollinger Bands(20, 2σ) have been inside the Keltner Channel(EMA20 ± 1.5 × ATR20) for at
least `min_squeeze_bars` bars, the market is coiled; the first M15 close outside the Bollinger
Bands after that gives the direction of the expansion.

Only inside `session_start`–`session_end` UTC (London + New York: liquid hours); one signal per
squeeze. Stop: the middle band (EMA20) ∓ sl_buffer_atr × ATR, which also caps the risk to about
one band width. Targets rr1 R / rr2 R.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.indicators import atr, ema
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register


@register
class SqueezeBreakout(Strategy):
    name = "squeeze_breakout"
    timeframe: ClassVar[Timeframe] = "M15"
    warmup = 60
    ttl_bars = 2

    class Params(Strategy.Params):
        period: int = 20
        bb_std: float = 2.0
        kc_atr: float = 1.5
        min_squeeze_bars: int = 6
        session_start: int = 7
        session_end: int = 20
        sl_buffer_atr: float = 0.2
        rr1: float = 1.5
        rr2: float = 3.0

    params: "SqueezeBreakout.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        f = frames["M15"][["open", "high", "low", "close"]].copy()
        mid = ema(f["close"], p.period)
        sd = f["close"].rolling(p.period).std(ddof=0)
        a = atr(f, p.period)
        f["mid"], f["atr"] = mid, a
        f["bb_up"], f["bb_dn"] = mid + p.bb_std * sd, mid - p.bb_std * sd
        inside = (f["bb_up"] < mid + p.kc_atr * a) & (f["bb_dn"] > mid - p.kc_atr * a)
        # Length of the squeeze that ended on the previous bar (consecutive inside bars).
        squeeze_id = (~inside).cumsum()
        run = inside.groupby(squeeze_id).cumsum()
        f["squeeze_len"] = run.shift(1).fillna(0)
        breaks = (f["squeeze_len"] >= p.min_squeeze_bars) & (
            (f["close"] > f["bb_up"]) | (f["close"] < f["bb_dn"])
        )
        # A close outside the bands can leave the bands still inside the channel, so the squeeze
        # goes on and the next closes outside would fire again (B3: two thirds of the signals
        # were such repeats). Only the squeeze's first break counts, at any hour.
        first = breaks & (breaks.astype(int).groupby(squeeze_id.shift(1)).cumsum() == 1)
        hours = f.index.hour
        in_session = (hours >= p.session_start) & (hours < p.session_end)
        f["fire"] = in_session & first
        return f

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["fire"].fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not ctx.get("fire"):
            return None
        a, mid, close = ctx.get("atr"), ctx.get("mid"), float(ctx.get("close"))
        if np.isnan(a) or np.isnan(mid):
            return None
        direction: Direction = "BUY" if close > ctx.get("bb_up") else "SELL"
        sign = 1 if direction == "BUY" else -1
        stop = round(float(mid) - sign * p.sl_buffer_atr * a, 3)
        if sign * (close - stop) <= 0:
            return None
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=0.62,
            reasons=(
                Reason("volatility_squeeze", {"bars": int(ctx.get("squeeze_len"))}),
                Reason("band_break", {"side": "high" if direction == "BUY" else "low"}),
            ),
        )
