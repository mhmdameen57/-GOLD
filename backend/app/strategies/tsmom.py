"""Multi-horizon time-series momentum, volatility-scaled (TSMOM; docs/research/top-10-strategies
-2026-12.md #1 and #2, docs/reports/tsmom.md).

The literature's form of trend following (Moskowitz-Ooi-Pedersen 2012, Hurst-Ooi-Pedersen 2017):
at each rebalance the signal is the average of sign(past return) over 1, 3 and 12 months
(21, 63, 252 trading days), so it is one of -1, -1/3, +1/3, +1. The position is that fraction of
a position sized to a target volatility with the recent realised volatility (EWMA of squared
daily returns, centre of mass 60 days), and it is held until the signal changes. It re-states
daily_trend (a channel breakout, rejected) the way the evidence was gathered.

Mapping onto our signal/trade engine (the smallest change that keeps the test honest):

- A signal *change* at a daily close is a rebalance: the open position closes at the next open
  and the new signal's position opens at that same open (engine `signal_exit`, `exit_signal`
  column). With `rebalance="weekly"` the signal is only re-read at the week's last session.
- Size: the engine sizes by stop distance at `risk_percent` of equity. The stop is placed
  `stop_sigmas` daily sigmas (in price) / |signal| from the entry, so

      notional / equity = risk% * |signal| / (stop_sigmas * sigma_daily)

  which is volatility targeting with an annual target of risk% * sqrt(252) / stop_sigmas
  (risk 2 %, the hard cap, and 6 sigmas: 5.3 %). The volatility used is floored at `min_vol`
  (annual %), which caps the leverage (risk 2 %: about 1.06x). The stop is wide on purpose: it
  is risk accounting (each trade's R), not a signal; after a stop the engine re-enters at the
  next open if the signal still stands. No trailing, no target (exit_mode "trail" with empty
  trailing columns).
- `allow_short=False` is long/flat. `regime` adds the long-horizon filter of strategy #2: longs
  only while the 12- or 24-month return is positive (shorts only while it is negative).

Live paper tracking has no signal exit: keep this strategy disabled until it does.
"""

from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd
from pydantic import Field

from app.data.market_hours import to_server_wall
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

TRADING_DAYS = 252
REGIME_DAYS = {"12m": 252, "24m": 504}
FRIDAY = 4


@register
class TSMOM(Strategy):
    name = "tsmom"
    timeframe: ClassVar[Timeframe] = "D1"
    warmup = 260  # the 12-month horizon; a 24-month regime filter waits for its own history
    ttl_bars = 1  # act on the next daily open or not at all
    engine_overrides: ClassVar[dict[str, Any]] = {"exit_mode": "trail", "signal_exit": True}

    class Params(Strategy.Params):
        h_short: int = Field(21, ge=1)
        h_mid: int = Field(63, ge=1)
        h_long: int = Field(252, ge=1)
        vol_com: int = Field(60, ge=1)  # EWMA centre of mass of squared daily returns (days)
        stop_sigmas: float = Field(6.0, gt=0)
        min_vol: float = Field(5.0, gt=0)  # annual %, floor of the volatility used for size
        allow_short: bool = True
        regime: Literal["off", "12m", "24m"] = "off"
        rebalance: Literal["daily", "weekly"] = "daily"

    params: "TSMOM.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        close = d1["close"]
        signs = [np.sign(close / close.shift(h) - 1) for h in (p.h_short, p.h_mid, p.h_long)]
        score = (signs[0] + signs[1] + signs[2]) / 3  # NaN until every horizon is known
        if p.regime != "off":
            trend = close / close.shift(REGIME_DAYS[p.regime]) - 1
            known = trend.notna()
            score = score.where(~known | (score <= 0) | (trend > 0), 0.0)
            score = score.where(~known | (score >= 0) | (trend < 0), 0.0)
            score = score.where(known)
        if not p.allow_short:
            score = score.clip(lower=0)
        if p.rebalance == "weekly":
            # Re-read only at the week's last session (server Friday); held in between.
            friday = to_server_wall(pd.DatetimeIndex(d1.index)).dayofweek == FRIDAY
            score = score.where(friday).ffill()
        d1["score"] = score
        returns = close.pct_change()
        sigma = np.sqrt((returns**2).ewm(com=p.vol_com, min_periods=p.vol_com).mean())
        d1["sigma"] = np.maximum(sigma, p.min_vol / 100 / np.sqrt(TRADING_DAYS))
        # A rebalance: the signal at this close differs from the previous close's.
        held = score.fillna(0.0)
        d1["exit_signal"] = held.ne(held.shift(1)).to_numpy() & (np.arange(len(d1)) > 0)
        d1["trail_long"] = np.nan  # no trailing: the stop stays where it was placed
        d1["trail_short"] = np.nan
        return d1

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        s = features["score"]
        mask = np.array((s.notna() & s.ne(0) & features["sigma"].notna()).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        score, sigma = ctx.get("score"), ctx.get("sigma")
        if np.isnan(score) or np.isnan(sigma) or score == 0:
            return None
        close = float(ctx.get("close"))
        distance = self.params.stop_sigmas * float(sigma) * close / abs(float(score))
        direction: Direction = "BUY" if score > 0 else "SELL"
        stop = close - distance if direction == "BUY" else close + distance
        return self._vote(direction, close, stop, float(score))

    def _vote(self, direction: Direction, entry: float, stop: float, score: float) -> Vote:
        p = self.params
        stop = round(stop, 3)
        thirds = round(score * 3)
        reasons = [
            Reason(
                "tsmom_signal",
                {"score": f"{thirds:+d}/3", "days": f"{p.h_short}/{p.h_mid}/{p.h_long}"},
            )
        ]
        if p.regime != "off":
            reasons.append(Reason("momentum_regime", {"months": p.regime.removesuffix("m")}))
        return Vote(
            direction=direction,
            entry=entry,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, entry, stop)),
            confidence=round(min(abs(score), 1.0), 3),
            reasons=tuple(reasons),
        )
