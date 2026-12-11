"""Trading costs for backtests (FR-BT-02). All values in USD per ounce unless noted.

Overnight financing (swap): a CFD position held through the daily rollover (17:00 New York)
pays or earns the broker's swap. It is modelled as an annual rate on the position's notional
(entry price x ounces), charged per rollover night with a 360-day year, triple on one weekday
(the broker's way of charging the weekend). The defaults are an ASSUMPTION, deliberately on the
expensive side (about 5 % a year of USD financing plus a 2 % broker markup for longs; a short
earns nothing and pays the markup): the owner must replace them with the broker's real swap
rates (docs/reports/tsmom.md). A broker that quotes $X per lot per night at price P has
pct = X * 360 / (P * 100) * 100 (100 oz per lot).
"""

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from app.data.market_hours import to_server_wall

SWAP_YEAR_DAYS = 360


@dataclass(frozen=True)
class CostModel:
    # Spread widens around the daily rollover and thin early-Asia hours.
    spread_normal: float = 0.30
    spread_wide: float = 0.60
    wide_hours_utc: tuple[int, ...] = (21, 22, 23, 0)
    commission_per_lot: float = 7.0  # USD per lot, round turn
    max_slippage: float = 0.10  # uniform 0…max, applied against us on market entries and stops
    seed: int = 42  # slippage is random but reproducible
    # Swap, % a year of the notional, positive = we pay (negative = the broker pays us).
    swap_long_pct: float = 7.0
    swap_short_pct: float = 2.0
    swap_triple_weekday: int = 2  # Monday = 0: the rollover of this New York weekday counts 3x

    def spreads(self, index: pd.DatetimeIndex) -> "np.ndarray[Any, np.dtype[np.float64]]":
        wide = np.isin(index.hour, self.wide_hours_utc)
        return np.where(wide, self.spread_wide, self.spread_normal).astype(float)

    @property
    def has_swap(self) -> bool:
        return bool(self.swap_long_pct or self.swap_short_pct)

    def rollovers(self, index: pd.DatetimeIndex) -> "np.ndarray[Any, np.dtype[np.float64]]":
        """Swap nights charged up to each time (a running count from a fixed origin): the nights
        a position pays between `a` and `b` are rollovers(b) - rollovers(a).

        A rollover is 17:00 New York (= 00:00 server time) after each Monday…Friday session;
        the one after `swap_triple_weekday` counts 3 nights. A position opened at the instant
        of a rollover (a daily bar's open) does not pay it; one closed at that instant does."""
        if len(index) == 0:
            return np.empty(0)
        # The rollover at server midnight closes the New York day before it: shift back a day.
        server_days = to_server_wall(index).to_numpy().astype("datetime64[D]").astype(np.int64)
        days = server_days - 1
        weights = np.array([1, 1, 1, 1, 1, 0, 0], dtype=float)  # Monday … Sunday
        weights[self.swap_triple_weekday] = 3
        prefix = np.concatenate([[0.0], np.cumsum(weights)])
        m = days + 3  # 1970-01-01 was a Thursday: m % 7 is the weekday, Monday = 0
        return np.asarray((m // 7) * weights.sum() + prefix[m % 7 + 1], dtype=float)

    def swap(self, direction: str, nights: float, entry_price: float, ounces: float) -> float:
        """Swap paid (USD, positive = cost) for `ounces` held `nights` from `entry_price`."""
        pct = self.swap_long_pct if direction == "BUY" else self.swap_short_pct
        return pct / 100 / SWAP_YEAR_DAYS * nights * entry_price * ounces

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
