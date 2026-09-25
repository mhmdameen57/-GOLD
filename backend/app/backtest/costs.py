"""Trading costs for backtests (FR-BT-02). All values in USD per ounce unless noted."""

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CostModel:
    # Spread widens around the daily rollover and thin early-Asia hours.
    spread_normal: float = 0.30
    spread_wide: float = 0.60
    wide_hours_utc: tuple[int, ...] = (21, 22, 23, 0)
    commission_per_lot: float = 7.0  # USD per lot, round turn
    max_slippage: float = 0.10  # uniform 0…max, applied against us on market entries and stops
    seed: int = 42  # slippage is random but reproducible

    def spreads(self, index: pd.DatetimeIndex) -> "np.ndarray[Any, np.dtype[np.float64]]":
        wide = np.isin(index.hour, self.wide_hours_utc)
        return np.where(wide, self.spread_wide, self.spread_normal).astype(float)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
