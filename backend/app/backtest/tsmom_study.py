"""Portfolio view of the TSMOM variants (docs/reports/tsmom.md): the metrics the literature
uses, the cost of the swap, and buy-and-hold gold over the same days.

The robustness gate (app.backtest.robustness) judges trades; this judges the account the way
Moskowitz-Ooi-Pedersen and Hurst-Ooi-Pedersen do: annualised return and volatility, Sharpe
(daily, risk-free rate 0, like app.backtest.metrics), maximum drawdown of the marked-to-market
equity, exposure (share of days in a position), each with the default swap and without it.
Development period only: the last `holdout_months` stay out, as in the robustness gate.

    python -m app.backtest.tsmom_study --from 2007-06-01 --to 2026-09-19 --risk 2 \\
        --balance 1000000 --out ../docs/reports/data/tsmom-study.json
"""

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig, run_backtest
from app.backtest.metrics import TRADING_DAYS, compute_metrics, trading_day_closes, with_marks
from app.strategies import TSMOM

# The pre-registered variants (docs/research/experiments.jsonl, "kind": "preregistration").
VARIANTS: dict[str, dict[str, Any]] = {
    "A_long_short_daily": {},
    "B_long_flat_24m_regime": {"allow_short": False, "regime": "24m"},
    "C_long_short_weekly": {"rebalance": "weekly"},
}


def curve_stats(daily: pd.Series) -> dict[str, float | None]:
    """Annualised figures of a daily equity (or price) series."""
    daily = daily.dropna()
    if len(daily) < 3:
        return {"cagr_pct": None, "vol_pct": None, "sharpe": None, "max_drawdown_pct": None}
    r = daily.pct_change().dropna()
    years = len(r) / TRADING_DAYS
    std = float(r.std(ddof=1))
    peak = daily.cummax()
    return {
        "cagr_pct": round(((daily.iloc[-1] / daily.iloc[0]) ** (1 / years) - 1) * 100, 2),
        "vol_pct": round(std * np.sqrt(TRADING_DAYS) * 100, 2),
        "sharpe": round(float(r.mean()) / std * np.sqrt(TRADING_DAYS), 3) if std else None,
        "max_drawdown_pct": round(float(((peak - daily) / peak).max()) * 100, 2),
    }


def exposure(res: BacktestResult, index: pd.DatetimeIndex) -> float:
    """Share of the period's daily bars with a position open."""
    inside = (index >= res.start) & (index <= res.end)
    held = np.zeros(len(index), dtype=bool)
    for t in res.trades:
        held |= (index >= t.entry_time) & (index < t.exit_time)
    return round(float(held[inside].mean()), 3) if inside.any() else 0.0


def account(res: BacktestResult, index: pd.DatetimeIndex) -> dict[str, Any]:
    m = compute_metrics(res.trades, res.equity, res.initial_balance, res.marked)
    daily = trading_day_closes(with_marks(res.equity, res.marked))
    hold = [(t.exit_time - t.entry_time).days for t in res.trades]
    return {
        "trades": m.trades,
        "long": m.long_trades,
        "short": m.short_trades,
        "profit_factor": m.profit_factor and round(m.profit_factor, 3),
        "net_profit": round(m.net_profit, 2),
        "swap_paid": round(sum(t.swap for t in res.trades), 2),
        "commission_paid": round(sum(t.commission for t in res.trades), 2),
        "exposure": exposure(res, index),
        "median_hold_days": float(np.median(hold)) if hold else None,
        "first_entry": res.trades[0].entry_time if res.trades else None,
        "daily": daily,
    }


def buy_and_hold(close: pd.Series, start: pd.Timestamp, end: pd.Timestamp, swap_pct: float) -> Any:
    """Gold held from `start` to `end` at the daily closes: as spot (no financing) and as an
    unlevered CFD that pays `swap_pct` a year on its notional (360-day year, every calendar
    day, the triple-Wednesday convention averaged out)."""
    c = close[(close.index >= start) & (close.index < end)]
    days = trading_day_closes(c)
    calendar = np.diff(days.index.to_numpy()).astype("timedelta64[D]").astype(float)
    financing = np.concatenate([[1.0], np.cumprod(1 - swap_pct / 100 / 360 * calendar)])
    cfd = days * financing
    return {"spot": curve_stats(days), "cfd_with_swap": curve_stats(cfd), "daily": days}


def yearly(daily: pd.Series) -> dict[int, float]:
    last = daily.groupby(daily.index.year).last()
    first = daily.iloc[0]
    out = {}
    prev = first
    for y, v in last.items():
        out[int(y)] = round((float(v) / float(prev) - 1) * 100, 1)
        prev = v
    return out


def study(
    frames: dict[Any, pd.DataFrame],
    start: pd.Timestamp,
    end: pd.Timestamp,
    *,
    risk_percent: float,
    balance: float,
    costs: CostModel | None = None,
) -> dict[str, Any]:
    costs = costs or CostModel()
    no_swap = replace(costs, swap_long_pct=0.0, swap_short_pct=0.0)
    config = EngineConfig(
        initial_balance=balance, risk_percent=risk_percent, **TSMOM.engine_overrides
    )
    index = pd.DatetimeIndex(frames["D1"].index)
    out: dict[str, Any] = {"variants": {}}
    runs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for name, params in VARIANTS.items():
        s = TSMOM(params)
        feats = s.prepare(frames)
        runs[name] = (
            account(run_backtest(s, feats, costs, config, start=start, end=end), index),
            account(run_backtest(s, feats, no_swap, config, start=start, end=end), index),
        )
        out["variants"][name] = {"params": s.params.model_dump()}
    # One common window for every variant and for buy-and-hold: from the last variant's first
    # entry (the 24-month filter needs two years of history first).
    first_trade = max(a["first_entry"] for a, _ in runs.values() if a["first_entry"] is not None)
    common = trading_day_closes(pd.Series([0.0], index=[first_trade])).index[0]
    dailies: dict[str, pd.Series] = {}
    for name, (with_swap, without) in runs.items():
        for a in (with_swap, without):
            daily = a.pop("daily")
            a.pop("first_entry")
            a.update(curve_stats(daily[daily.index >= common]))
            dailies.setdefault(name, daily[daily.index >= common])
        out["variants"][name] |= {
            "with_swap": with_swap,
            "without_swap": without,
            "yearly_return_pct": yearly(dailies[name]),
        }
    bh = buy_and_hold(frames["D1"]["close"], first_trade, end, costs.swap_long_pct)
    bh_daily = bh.pop("daily")
    out["buy_and_hold"] = {**bh, "yearly_return_pct": yearly(bh_daily)}
    gold = bh_daily.pct_change()
    for name, daily in dailies.items():
        both = pd.concat([daily.pct_change(), gold], axis=1, join="inner").dropna()
        out["variants"][name]["correlation_with_gold"] = round(
            float(both.iloc[:, 0].corr(both.iloc[:, 1])), 3
        )
    out["period"] = [first_trade.date().isoformat(), end.date().isoformat()]
    out["implied_vol_target_pct"] = round(
        risk_percent * np.sqrt(TRADING_DAYS) / TSMOM.Params().stop_sigmas, 2
    )
    return out


def _row(name: str, a: dict[str, Any]) -> str:
    return (
        f"  {name:28} trades {a['trades']:>4}  PF {a['profit_factor']}  CAGR {a['cagr_pct']}%  "
        f"vol {a['vol_pct']}%  Sharpe {a['sharpe']}  maxDD {a['max_drawdown_pct']}%  "
        f"exposure {a['exposure']}  swap ${a['swap_paid']:,.0f}"
    )


async def _main(argv: list[str]) -> int:
    from app.backtest.runner import load_frames, warmup_margin
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.backtest.tsmom_study")
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", required=True)
    parser.add_argument("--holdout-months", type=int, default=6)
    parser.add_argument("--risk", type=float, default=2.0)
    parser.add_argument("--balance", type=float, default=1_000_000.0)
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--swap-long", type=float, default=CostModel.swap_long_pct, help="%% a year, + = cost"
    )
    parser.add_argument(
        "--swap-short", type=float, default=CostModel.swap_short_pct, help="%% a year, + = cost"
    )
    args = parser.parse_args(argv)
    start = pd.Timestamp(datetime.fromisoformat(args.start).replace(tzinfo=UTC))
    end_all = pd.Timestamp(datetime.fromisoformat(args.end).replace(tzinfo=UTC))
    end = end_all - pd.DateOffset(months=args.holdout_months)  # the holdout stays out
    async with get_sessionmaker()() as s:
        frames = await load_frames(
            s,
            "XAUUSD",
            ("D1",),
            start.to_pydatetime(),
            end_all.to_pydatetime(),
            warmup=warmup_margin(TSMOM),
        )
    await dispose_engine()
    r = await asyncio.to_thread(
        study,
        frames,
        start,
        end,
        risk_percent=args.risk,
        balance=args.balance,
        costs=CostModel(swap_long_pct=args.swap_long, swap_short_pct=args.swap_short),
    )
    print(
        f"TSMOM study {r['period'][0]} → {r['period'][1]}  (vol target ≈ "
        f"{r['implied_vol_target_pct']}% at risk {args.risk}%)"
    )
    for name, v in r["variants"].items():
        print(_row(name, v["with_swap"]))
        print(_row("  (no swap)", v["without_swap"]))
        print(f"  {'':28} correlation with gold {v['correlation_with_gold']}")
    bh = r["buy_and_hold"]
    print(f"  buy & hold spot: {bh['spot']}")
    print(f"  buy & hold CFD (swap): {bh['cfd_with_swap']}")
    if args.out:
        text = json.dumps(r, indent=2, default=str)
        await asyncio.to_thread(Path(args.out).write_text, text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(asyncio.run(_main(sys.argv[1:])))
