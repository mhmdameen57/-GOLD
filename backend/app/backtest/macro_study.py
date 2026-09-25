"""Does the macro score help? (P6-T05) — each strategy with and without the macro filter.

The filter is exactly the live rule (app.signals.aggregator): confidence + 0.10 x macro x dir
must stay >= min_confidence, else the signal is rejected. The macro score is known-at-the-time
(publication lags, app.analysis.macro) and has no fitted parameters, so the whole period is out
of sample; the last `holdout` months are also reported on their own. News sentiment has no
history, so the backtest uses the dollar and real-yield parts only.

    uv run --extra mt5 python -m app.backtest.macro_study london_breakout trend_pullback \
        --from 2021-10-01 --out ../docs/reports/data/macro-study.json
"""

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd

from app.analysis.macro import DOLLAR, REAL_YIELD, component_series, score_at
from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, Trade, run_backtest
from app.data.types import TF_DELTA
from app.signals.aggregator import MACRO_MAX_SHIFT
from app.strategies import REGISTRY
from app.strategies.base import BarContext, Strategy, Vote


class MacroFiltered:
    """The wrapped strategy, minus the votes the macro shift would push below min_confidence."""

    def __init__(self, strategy: Strategy, macro: pd.Series, min_confidence: float) -> None:
        self.strategy, self.macro, self.min_confidence = strategy, macro, min_confidence
        self.removed = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.strategy, name)

    def candidates(self, features: pd.DataFrame) -> Any:
        return self.strategy.candidates(features)

    def evaluate(self, ctx: BarContext) -> Vote | None:
        vote = self.strategy.evaluate(ctx)
        if vote is None:
            return None
        m = float(self.macro.iloc[ctx.i])
        sign = 1 if vote.direction == "BUY" else -1
        if vote.confidence + MACRO_MAX_SHIFT * m * sign < self.min_confidence:
            self.removed += 1
            return None
        return replace(vote)


def _stats(trades: list[Trade]) -> dict[str, Any]:
    pnl = np.array([t.pnl for t in trades], dtype=float)
    gains, losses = pnl[pnl > 0].sum(), -pnl[pnl <= 0].sum()
    return {
        "trades": len(trades),
        "net": round(float(pnl.sum()), 2),
        "profit_factor": round(float(gains / losses), 3) if losses else None,
        "win_rate": round(float((pnl > 0).mean()), 3) if len(pnl) else None,
        "avg_r": round(float(np.mean([t.r_multiple for t in trades])), 3) if trades else None,
    }


def _by_year(trades: list[Trade]) -> dict[str, Any]:
    years: dict[int, list[Trade]] = {}
    for t in trades:
        years.setdefault(t.entry_time.year, []).append(t)
    return {str(y): _stats(ts)["profit_factor"] for y, ts in sorted(years.items())}


def study(
    name: str,
    params: dict[str, Any],
    frames: dict[str, pd.DataFrame],
    components: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    holdout_from: pd.Timestamp,
    min_confidence: float = 0.6,
) -> dict[str, Any]:
    cls = REGISTRY[name]
    strategy = cls(params)
    features = strategy.prepare(frames)  # type: ignore[arg-type]
    config = EngineConfig(**cls.engine_overrides)
    # The score known when the entry bar closes.
    closes = pd.DatetimeIndex(features.index + TF_DELTA[cls.timeframe])
    macro = score_at(components, closes)
    base = run_backtest(strategy, features, CostModel(), config, start=start, end=end)
    wrapped = MacroFiltered(strategy, macro, min_confidence)
    filt = run_backtest(
        cast(Strategy, wrapped), features, CostModel(), config, start=start, end=end
    )

    def aligned(t: Trade) -> float:
        return float(macro.asof(t.signal_time + TF_DELTA[cls.timeframe])) * (
            1 if t.direction == "BUY" else -1
        )

    with_macro = [t for t in base.trades if aligned(t) > 0.2]
    against = [t for t in base.trades if aligned(t) < -0.2]
    return {
        "strategy": name,
        "params": params,
        "baseline": _stats(base.trades),
        "filtered": _stats(filt.trades),
        "baseline_by_year": _by_year(base.trades),
        "filtered_by_year": _by_year(filt.trades),
        "holdout_baseline": _stats([t for t in base.trades if t.entry_time >= holdout_from]),
        "holdout_filtered": _stats([t for t in filt.trades if t.entry_time >= holdout_from]),
        "macro_aligned": _stats(with_macro),
        "macro_against": _stats(against),
        "votes_removed": wrapped.removed,
    }


DEFAULT_PARAMS: dict[str, dict[str, Any]] = {
    "london_breakout": {"window_start": 8, "rr1": 1.5, "max_range_atr": 1.5},
}


async def _main(argv: list[str]) -> int:
    from sqlalchemy import select

    from app.backtest.runner import load_frames
    from app.db import dispose_engine, get_sessionmaker
    from app.models.market import MacroSeries

    parser = argparse.ArgumentParser(prog="python -m app.backtest.macro_study")
    parser.add_argument("strategies", nargs="+", choices=sorted(REGISTRY))
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", default=None)
    parser.add_argument("--holdout-months", type=int, default=6)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    start = pd.Timestamp(datetime.fromisoformat(args.start).replace(tzinfo=UTC))
    end = pd.Timestamp(
        datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else datetime.now(UTC)
    )
    holdout_from = end - pd.DateOffset(months=args.holdout_months)

    async with get_sessionmaker()() as s:
        rows = (
            await s.execute(
                select(MacroSeries.series_id, MacroSeries.date, MacroSeries.value).where(
                    MacroSeries.series_id.in_((DOLLAR, REAL_YIELD))
                )
            )
        ).all()
        frames_by: dict[str, Any] = {}
        for name in args.strategies:
            cls = REGISTRY[name]
            frames_by[name] = await load_frames(
                s,
                "XAUUSD",
                (cls.timeframe, *cls.higher_timeframes),
                start - pd.Timedelta(days=60),
                end,
                events=cls.needs_events,
            )
    await dispose_engine()
    data: dict[str, dict[Any, float]] = {DOLLAR: {}, REAL_YIELD: {}}
    for sid, d, v in rows:
        data[sid][d] = v
    components = component_series(pd.Series(data[DOLLAR]), pd.Series(data[REAL_YIELD]))

    results = []
    for name in args.strategies:
        r = await asyncio.to_thread(
            study,
            name,
            DEFAULT_PARAMS.get(name, {}),
            frames_by[name],
            components,
            start,
            end,
            holdout_from,
        )
        results.append(r)
        b, f = r["baseline"], r["filtered"]
        print(
            f"{name:18} base PF {b['profit_factor']} ({b['trades']})  macro PF "
            f"{f['profit_factor']} ({f['trades']})  | aligned PF "
            f"{r['macro_aligned']['profit_factor']} ({r['macro_aligned']['trades']})  against PF "
            f"{r['macro_against']['profit_factor']} ({r['macro_against']['trades']})  | holdout "
            f"{r['holdout_baseline']['profit_factor']} -> {r['holdout_filtered']['profit_factor']}"
        )
    if args.out:
        text = json.dumps(results, indent=2, default=str)
        await asyncio.to_thread(Path(args.out).write_text, text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
