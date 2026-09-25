"""Multi-timeframe features without lookahead (P2 / FR-ANL-06).

A higher-timeframe bar is only usable once it has closed. For an entry bar that closes at T, we
attach the values of the last higher-TF bar whose close time is <= T.
"""

from collections.abc import Sequence

import pandas as pd

from app.data.types import TF_DELTA, Timeframe


def attach_higher(
    entry: pd.DataFrame,
    entry_tf: Timeframe,
    higher: pd.DataFrame,
    higher_tf: Timeframe,
    columns: Sequence[str],
    prefix: str,
) -> pd.DataFrame:
    left = pd.DataFrame(
        {"_close_time": entry.index + TF_DELTA[entry_tf]}, index=entry.index
    ).reset_index()
    right = higher[list(columns)].copy()
    right["_available"] = higher.index + TF_DELTA[higher_tf]
    right = right.reset_index(drop=True).sort_values("_available")
    merged = pd.merge_asof(
        left.sort_values("_close_time"),
        right,
        left_on="_close_time",
        right_on="_available",
        direction="backward",
    ).set_index(entry.index.name or "time")
    out = entry.copy()
    for col in columns:
        out[f"{prefix}{col}"] = merged[col].to_numpy()
    return out
