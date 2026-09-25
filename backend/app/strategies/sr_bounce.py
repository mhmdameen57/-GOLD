"""Support/resistance bounce (P3-T16).

Levels come from H4 swing highs and lows that were already confirmed when the H1 bar closed
(a swing needs `right` more H4 bars, so it is known only then). A level's strength is the number
of those swings within `level_tolerance_atr` × H4 ATR of each other — highs and lows both count,
since broken resistance becomes support.

BUY when the H1 bar that just closed is a bullish rejection (hammer or bullish engulfing), its low
touched a level with ≥ `min_touches` swings in the last `lookback_h4` H4 bars, and it closed back
above the level. Stop: below the bar's low − sl_buffer_atr × H1 ATR. Targets rr1/rr2. SELL mirrors.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis import patterns
from app.analysis.indicators import atr
from app.analysis.structure import swing_points
from app.data.types import TF_DELTA, Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register


@register
class SRBounce(Strategy):
    name = "sr_bounce"
    timeframe: ClassVar[Timeframe] = "H1"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("H4",)
    warmup = 120

    class Params(Strategy.Params):
        min_touches: int = 3
        lookback_h4: int = 120  # ≈ 20 trading days
        level_tolerance_atr: float = 0.25
        sl_buffer_atr: float = 0.3
        max_sl_atr: float = 3.0

    params: "SRBounce.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        h1 = frames["H1"][["open", "high", "low", "close"]].copy()
        h1["atr"] = atr(h1, 14)
        h1["hammer"] = patterns.hammer(h1)
        h1["star"] = patterns.shooting_star(h1)
        h1["bull_rej"] = h1["hammer"] | patterns.bullish_engulfing(h1)
        h1["bear_rej"] = h1["star"] | patterns.bearish_engulfing(h1)

        h4 = frames["H4"][["open", "high", "low", "close"]].copy()
        h4_atr = atr(h4, 14)
        sw = swing_points(h4)
        right = 2
        # A pivot at H4 bar k is confirmed once bar k+right has closed.
        confirm_time = h4.index.to_series().shift(-right) + TF_DELTA["H4"]
        rows = []
        for col in ("swing_high", "swing_low"):
            s = sw[col].dropna()
            rows.append(
                pd.DataFrame(
                    {
                        "price": s.to_numpy(),
                        "available": confirm_time.loc[s.index].to_numpy(),
                        "pivot_time": s.index,
                    }
                )
            )
        swings = pd.concat(rows).dropna().sort_values("available").reset_index(drop=True)

        close_time = h1.index + TF_DELTA["H1"]
        h4_atr_now = pd.merge_asof(
            pd.DataFrame({"t": close_time}),
            pd.DataFrame({"t": h4.index + TF_DELTA["H4"], "a": h4_atr.to_numpy()}),
            on="t",
            direction="backward",
        )["a"].to_numpy()

        support = np.full(len(h1), np.nan)
        support_n = np.zeros(len(h1), dtype=int)
        resistance = np.full(len(h1), np.nan)
        resistance_n = np.zeros(len(h1), dtype=int)

        # Compare as UTC nanoseconds: tz-aware columns become object arrays under to_numpy().
        def ns(values: Any) -> "np.ndarray[Any, np.dtype[np.int64]]":
            return np.asarray(pd.DatetimeIndex(pd.to_datetime(values, utc=True)).as_unit("ns").asi8)

        avail = ns(swings["available"])
        prices = swings["price"].to_numpy()
        pivots = ns(swings["pivot_time"])
        close_ns = ns(close_time)
        window = pd.Timedelta(TF_DELTA["H4"] * p.lookback_h4).value
        cand = (h1["bull_rej"] | h1["bear_rej"]).to_numpy()
        lows, highs = h1["low"].to_numpy(), h1["high"].to_numpy()
        for i in np.flatnonzero(cand):
            if np.isnan(h4_atr_now[i]):
                continue
            ct = close_ns[i]
            known = (avail <= ct) & (pivots >= ct - window)
            if not known.any():
                continue
            px = prices[known]
            tol = p.level_tolerance_atr * h4_atr_now[i]
            for probe, out, count in (
                (lows[i], support, support_n),
                (highs[i], resistance, resistance_n),
            ):
                near = px[np.abs(px - probe) <= tol]
                if len(near):
                    out[i], count[i] = near.mean(), len(near)
        h1["support"], h1["support_n"] = support, support_n
        h1["resistance"], h1["resistance_n"] = resistance, resistance_n
        return h1

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        n = self.params.min_touches
        f = features
        mask = np.array(
            (
                (f["bull_rej"] & (f["support_n"] >= n) & (f["close"] > f["support"]))
                | (f["bear_rej"] & (f["resistance_n"] >= n) & (f["close"] < f["resistance"]))
            ).to_numpy(dtype=bool)
        )
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        a = ctx.get("atr")
        close = float(ctx.get("close"))
        if np.isnan(a):
            return None
        if (
            ctx.get("bull_rej")
            and ctx.get("support_n") >= p.min_touches
            and close > ctx.get("support")
        ):
            return self._vote(
                "BUY",
                close,
                float(ctx.get("low")) - p.sl_buffer_atr * a,
                a,
                int(ctx.get("support_n")),
                "hammer" if ctx.get("hammer") else "bullish_engulfing",
            )
        if (
            ctx.get("bear_rej")
            and ctx.get("resistance_n") >= p.min_touches
            and close < ctx.get("resistance")
        ):
            return self._vote(
                "SELL",
                close,
                float(ctx.get("high")) + p.sl_buffer_atr * a,
                a,
                int(ctx.get("resistance_n")),
                "shooting_star" if ctx.get("star") else "bearish_engulfing",
            )
        return None

    def _vote(
        self, direction: Direction, entry: float, stop: float, a: float, touches: int, pattern: str
    ) -> Vote | None:
        stop = round(stop, 3)
        if abs(entry - stop) > self.params.max_sl_atr * a or (direction == "BUY") != (stop < entry):
            return None
        buy = direction == "BUY"
        return Vote(
            direction=direction,
            entry=entry,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, entry, stop)),
            confidence=round(min(0.8, 0.6 + 0.03 * (touches - self.params.min_touches)), 3),
            reasons=(
                Reason("support_touch" if buy else "resistance_touch", {"touches": touches}),
                Reason(pattern),
            ),
        )
