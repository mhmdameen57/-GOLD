"""ML signal filter study (P6-T06): can a model tell, at signal time, which trades reach TP1?

Samples = a strategy's backtest trades. Features (known at the signal bar close, no lookahead):
hour, weekday, direction; volatility regime (ATR14/ATR100, ATR/price); RSI14; distance to EMA
20/50/200 and 5/20-bar momentum in ATR, all signed by direction ("with the trade" is positive);
the market-structure trend state (signed) and distance to the nearest support/resistance zone;
the macro score (signed); the stop distance in ATR; the vote confidence.
Target: the first exit is TP1 (reached before the stop / time stop).

Protocol, fixed before looking at results:
  * LightGBM (small: 7 leaves, 20 samples per leaf, 200 trees at 0.05) with TimeSeriesSplit(5):
    each fold trains only on earlier trades and is scored on the next block;
  * filter = keep trades whose predicted probability is >= the 30th percentile of the model's
    predictions on its own training set (drops about the weakest 30 %);
  * adopt only if, pooled over the test folds, PF(kept) - PF(all) >= 0.10 while keeping >= 60 %
    of trades, AND the kept PF beats >= 95 % of random 30 % drops of the same trades.

    uv run --extra mt5 python -m app.ai.ml.study london_breakout structure_bounce --from 2021-10-01
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.indicators import atr, ema, rsi
from app.analysis.macro import component_series, score_at
from app.analysis.market_structure import analyze_structure
from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, Trade, run_backtest
from app.data.types import TF_DELTA
from app.strategies import REGISTRY

KEEP_QUANTILE = 0.30
MIN_PF_GAIN = 0.10
MIN_KEPT = 0.60
MODEL_PARAMS: dict[str, Any] = {
    "n_estimators": 200,
    "learning_rate": 0.05,
    "num_leaves": 7,
    "min_child_samples": 20,
    "subsample": 0.8,
    "subsample_freq": 1,
    "colsample_bytree": 0.8,
    "random_state": 7,
    "verbose": -1,
}


def bar_features(frame: pd.DataFrame, macro: pd.Series) -> pd.DataFrame:
    """Direction-free features per entry bar (causal: only this bar and earlier)."""
    f = pd.DataFrame(index=frame.index)
    c = frame["close"]
    a14, a100 = atr(frame, 14), atr(frame, 100)
    f["hour"] = frame.index.hour
    f["weekday"] = frame.index.weekday
    f["vol_regime"] = a14 / a100
    f["atr_pct"] = a14 / c * 100
    f["rsi"] = rsi(c, 14)
    for n in (20, 50, 200):
        f[f"ema{n}_dist"] = (c - ema(c, n)) / a14
    f["mom5"] = (c - c.shift(5)) / a14
    f["mom20"] = (c - c.shift(20)) / a14
    st = analyze_structure(frame[["open", "high", "low", "close"]])
    f["trend"] = st["trend"].astype(float)
    f["sup_dist"] = (c - st["sup_top"]) / a14
    f["res_dist"] = (st["res_bottom"] - c) / a14
    f["macro"] = macro.to_numpy()
    return f


SIGNED = ("ema20_dist", "ema50_dist", "ema200_dist", "mom5", "mom20", "trend", "macro")


def trade_rows(trades: list[Trade], feats: pd.DataFrame, a14: pd.Series) -> pd.DataFrame:
    rows = []
    for t in trades:
        if t.signal_time not in feats.index:
            continue
        x = feats.loc[t.signal_time].to_dict()
        sign = 1.0 if t.direction == "BUY" else -1.0
        for k in SIGNED:
            x[k] = x[k] * sign
        x["rsi"] = x["rsi"] if sign > 0 else 100 - x["rsi"]
        # For a BUY the support is the zone behind the trade; for a SELL the resistance is.
        behind, ahead = (
            (x["sup_dist"], x["res_dist"]) if sign > 0 else (x["res_dist"], x["sup_dist"])
        )
        x["zone_behind"], x["zone_ahead"] = behind, ahead
        del x["sup_dist"], x["res_dist"]
        x["direction"] = sign
        x["stop_atr"] = abs(t.entry_price - t.stop_loss) / float(a14.loc[t.signal_time])
        x["confidence"] = t.confidence
        x["_label"] = int(bool(t.exits) and t.exits[0].reason == "tp1")
        x["_pnl"] = t.pnl
        x["_time"] = t.signal_time
        rows.append(x)
    return pd.DataFrame(rows)


def _pf(pnl: np.ndarray) -> float | None:
    losses = -pnl[pnl <= 0].sum()
    return round(float(pnl[pnl > 0].sum() / losses), 3) if losses > 0 else None


def evaluate(data: pd.DataFrame, splits: int = 5, random_runs: int = 1000) -> dict[str, Any]:
    from lightgbm import LGBMClassifier
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import TimeSeriesSplit

    data = data.sort_values("_time").reset_index(drop=True)
    x = data.drop(columns=["_label", "_pnl", "_time"])
    y, pnl = data["_label"].to_numpy(), data["_pnl"].to_numpy(dtype=float)
    kept_mask = np.zeros(len(data), dtype=bool)
    tested = np.zeros(len(data), dtype=bool)
    probs = np.full(len(data), np.nan)
    folds = []
    for train, test in TimeSeriesSplit(n_splits=splits).split(x):
        model = LGBMClassifier(**MODEL_PARAMS)
        model.fit(x.iloc[train], y[train])
        train_p = np.asarray(model.predict_proba(x.iloc[train]))[:, 1]
        cut = float(np.quantile(train_p, KEEP_QUANTILE))
        p = np.asarray(model.predict_proba(x.iloc[test]))[:, 1]
        probs[test] = p
        keep = p >= cut
        kept_mask[test], tested[test] = keep, True
        folds.append(
            {
                "test_from": str(data["_time"].iloc[test[0]]),
                "trades": len(test),
                "pf_all": _pf(pnl[test]),
                "pf_kept": _pf(pnl[test][keep]),
                "kept": round(float(keep.mean()), 3),
            }
        )
    all_pnl, kept_pnl = pnl[tested], pnl[tested & kept_mask]
    pf_all, pf_kept = _pf(all_pnl), _pf(kept_pnl)
    kept_share = len(kept_pnl) / len(all_pnl)
    rng = np.random.default_rng(7)
    random_pfs = np.array(
        [
            _pf(rng.choice(all_pnl, size=len(kept_pnl), replace=False)) or 0.0
            for _ in range(random_runs)
        ]
    )
    beats = float((random_pfs < (pf_kept or 0)).mean())
    auc = float(roc_auc_score(y[tested], probs[tested])) if len(set(y[tested])) > 1 else None
    gain = (pf_kept or 0) - (pf_all or 0)
    return {
        "samples": len(data),
        "tp1_rate": round(float(y.mean()), 3),
        "oos_trades": int(tested.sum()),
        "auc": round(auc, 3) if auc is not None else None,
        "pf_all": pf_all,
        "pf_kept": pf_kept,
        "pf_gain": round(gain, 3),
        "kept_share": round(kept_share, 3),
        "beats_random_drop": round(beats, 3),
        "adopt": bool(gain >= MIN_PF_GAIN and kept_share >= MIN_KEPT and beats >= 0.95),
        "folds": folds,
    }


def study(name: str, params: dict[str, Any], frames: dict[str, pd.DataFrame], dollar: pd.Series,
          real: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, Any]:  # fmt: skip
    cls = REGISTRY[name]
    strategy = cls(params)
    features = strategy.prepare(frames)  # type: ignore[arg-type]
    res = run_backtest(
        strategy, features, CostModel(), EngineConfig(**cls.engine_overrides), start=start, end=end
    )
    base = frames[cls.timeframe]
    closes = pd.DatetimeIndex(base.index + TF_DELTA[cls.timeframe])
    macro = score_at(component_series(dollar, real), closes)
    feats = bar_features(base, macro)
    rows = trade_rows(res.trades, feats, atr(base, 14))
    return {"strategy": name, "params": params, **evaluate(rows)}


async def _main(argv: list[str]) -> int:
    from sqlalchemy import select

    from app.analysis.macro import DOLLAR, REAL_YIELD
    from app.backtest.macro_study import DEFAULT_PARAMS
    from app.backtest.runner import load_frames
    from app.db import dispose_engine, get_sessionmaker
    from app.models.market import MacroSeries

    parser = argparse.ArgumentParser(prog="python -m app.ai.ml.study")
    parser.add_argument("strategies", nargs="+", choices=sorted(REGISTRY))
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    start = pd.Timestamp(datetime.fromisoformat(args.start).replace(tzinfo=UTC))
    end = pd.Timestamp(
        datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else datetime.now(UTC)
    )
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
    series: dict[str, dict[Any, float]] = {DOLLAR: {}, REAL_YIELD: {}}
    for sid, d, v in rows:
        series[sid][d] = v
    results = []
    for name in args.strategies:
        r = await asyncio.to_thread(
            study,
            name,
            DEFAULT_PARAMS.get(name, {}),
            frames_by[name],
            pd.Series(series[DOLLAR]),
            pd.Series(series[REAL_YIELD]),
            start,
            end,
        )
        results.append(r)
        print(
            f"{name:18} samples {r['samples']:5}  TP1 {r['tp1_rate']:.2f}  AUC {r['auc']}  "
            f"PF {r['pf_all']} -> {r['pf_kept']} (gain {r['pf_gain']:+.3f}, kept "
            f"{r['kept_share']:.0%}, beats random {r['beats_random_drop']:.0%})  "
            f"ADOPT={r['adopt']}"
        )
    if args.out:
        text = json.dumps(results, indent=2, default=str)
        await asyncio.to_thread(Path(args.out).write_text, text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
