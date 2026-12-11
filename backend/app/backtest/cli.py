"""Run backtests from the command line and print/save a report (P2-T13).

    python -m app.backtest.cli trend_pullback --from 2022-01-01 --to 2026-09-19
    python -m app.backtest.cli trend_pullback --from 2022-01-01 --walk-forward \\
        --grid '{"rsi_low": [35, 40, 45], "rr1": [1.5, 2.0]}' --out wf.json

The gate for continuing to P3 (BUILD_PLAN P2): out-of-sample profit factor > 1.3 AND max
drawdown < 15 %.
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig
from app.backtest.metrics import (
    GATE_MAX_DRAWDOWN_PCT,
    GATE_MIN_PROFIT_FACTOR,
    Metrics,
    compute_metrics,
    eligibility,
)
from app.backtest.runner import add_intrabar, execute, load_frames, lock_config, warmup_margin
from app.backtest.walk_forward import WalkForwardResult
from app.risk.profit_lock import resolve
from app.strategies import REGISTRY

GATE_PF = GATE_MIN_PROFIT_FACTOR
GATE_MAX_DD = GATE_MAX_DRAWDOWN_PCT


def gate(m: Metrics) -> dict[str, Any]:
    result = eligibility(m.to_dict())
    assert result is not None  # noqa: S101
    return result


def format_metrics(m: Metrics) -> str:
    def f(v: float | None, spec: str = ".2f") -> str:
        return "—" if v is None else format(v, spec)

    return (
        f"trades {m.trades} (long {m.long_trades} / short {m.short_trades})  "
        f"win {f(m.win_rate and m.win_rate * 100, '.1f')}%  PF {f(m.profit_factor)}  "
        f"avgR {f(m.avg_r, '+.3f')}  net ${m.net_profit:,.0f} ({m.return_pct:+.1f}%)  "
        f"maxDD {m.max_drawdown_pct:.1f}% ({m.max_drawdown_days:.0f}d)  sharpe {f(m.sharpe)}  "
        f"worst streak {m.longest_losing_streak}"
    )


async def _main(argv: list[str]) -> int:
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.backtest.cli")
    parser.add_argument("strategy", choices=sorted(REGISTRY))
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", default=None)
    parser.add_argument("--params", default="{}", help="JSON object of strategy parameters")
    parser.add_argument("--walk-forward", action="store_true")
    parser.add_argument("--grid", default="{}", help="JSON object: param → list of values")
    parser.add_argument("--train-months", type=int, default=12)
    parser.add_argument("--test-months", type=int, default=3)
    parser.add_argument("--risk", type=float, default=1.0)
    parser.add_argument("--balance", type=float, default=10_000.0, help="starting account (USD)")
    parser.add_argument(
        "--swap-long", type=float, default=CostModel.swap_long_pct, help="%% a year, + = cost"
    )
    parser.add_argument(
        "--swap-short", type=float, default=CostModel.swap_short_pct, help="%% a year, + = cost"
    )
    parser.add_argument(
        "--exit-mode", choices=["partial", "tp1", "tp2", "trail"], default="partial"
    )
    parser.add_argument(
        "--lock",
        default="strategy",
        help='profit lock: "strategy" (its own, in R), "off", or pip levels '
        '"TRIGGER:LOCKED[,TRIGGER:LOCKED…][,trail]", e.g. "50:0,100:50,trail"',
    )
    parser.add_argument(
        "--intrabar", action="store_true", help="manage open positions on M1 candles"
    )
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--out", default=None)
    parser.add_argument("--derive", action="store_true", help="build timeframes from stored M1")
    args = parser.parse_args(argv)

    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else datetime.now(UTC)
    cls = REGISTRY[args.strategy]
    t0 = time.perf_counter()
    async with get_sessionmaker()() as s:
        frames = await load_frames(
            s,
            args.symbol,
            (cls.timeframe, *cls.higher_timeframes),
            start,
            end,
            derive_from_m1=args.derive,
            events=cls.needs_events,
            warmup=warmup_margin(cls),
        )
        if args.intrabar and "M1" not in frames:
            await add_intrabar(s, frames, args.symbol, start, end)
    await dispose_engine()
    loaded = time.perf_counter() - t0

    costs = CostModel(swap_long_pct=args.swap_long, swap_short_pct=args.swap_short)
    if ":" in args.lock:
        parts = args.lock.split(",")
        levels = [tuple(float(x) for x in p.split(":")) for p in parts if ":" in p]
        lock = resolve("pips", levels, "trail" in parts, cls)  # type: ignore[arg-type]
    else:
        lock = resolve(args.lock, [], False, cls)
    config = EngineConfig(
        **{
            "initial_balance": args.balance,
            "risk_percent": args.risk,
            "exit_mode": args.exit_mode,
            **cls.engine_overrides,
            **lock_config(lock),
            "intrabar": args.intrabar,
        }
    )
    mode = "walk_forward" if args.walk_forward else "single"
    grid = {
        "values": json.loads(args.grid),
        "train_months": args.train_months,
        "test_months": args.test_months,
    }
    t1 = time.perf_counter()
    result = await asyncio.to_thread(
        execute,
        args.strategy,
        json.loads(args.params),
        frames,
        start,
        end,
        costs,
        config,
        mode,
        grid,
    )
    elapsed = time.perf_counter() - t1

    report: dict[str, Any] = {
        "strategy": args.strategy,
        "from": start.date().isoformat(),
        "to": end.date().isoformat(),
        "mode": mode,
        "costs": costs.to_dict(),
        "config": config.to_dict(),
        "seconds": {"load": round(loaded, 1), "run": round(elapsed, 1)},
    }
    print(
        f"\n{args.strategy} · {mode} · {start:%Y-%m-%d} → {end:%Y-%m-%d}  "
        f"(load {loaded:.1f}s, run {elapsed:.1f}s)"
    )
    if isinstance(result, WalkForwardResult):
        for w in result.windows:
            tm = w.test_metrics
            print(
                f"  OOS {w.test_start}→{w.test_end}  params {w.params}  trades {tm['trades']:>3}  "
                f"PF {tm['profit_factor'] if tm['profit_factor'] is not None else '—'}  "
                f"net ${tm['net_profit']:,.0f}"
            )
        m = result.oos_metrics
        report |= {"windows": [asdict(w) for w in result.windows], "oos_metrics": m.to_dict()}
        print("OUT-OF-SAMPLE  " + format_metrics(m))
    else:
        assert isinstance(result, BacktestResult)  # noqa: S101
        m = compute_metrics(result.trades, result.equity, result.initial_balance, result.marked)
        yearly = (
            pd.Series([t.pnl for t in result.trades], index=[t.exit_time for t in result.trades])
            .groupby(lambda t: t.year)
            .agg(["count", "sum"])
            if result.trades
            else pd.DataFrame()
        )
        report |= {
            "metrics": m.to_dict(),
            "signals": result.signals,
            "skipped": result.skipped,
            "by_year": {
                int(y): {"trades": int(r["count"]), "net": round(float(r["sum"]), 2)}
                for y, r in yearly.iterrows()
            },
        }
        print("FULL PERIOD    " + format_metrics(m))
        for y, r in report["by_year"].items():
            print(f"  {y}: {r['trades']:>3} trades  net ${r['net']:>10,.0f}")
    report["gate"] = gate(m)
    print(
        f"GATE (PF > {GATE_PF} and maxDD < {GATE_MAX_DD}%, ≥30 trades): "
        f"{'PASS' if report['gate']['passed'] else 'FAIL'}"
    )
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")  # noqa: ASYNC240
    return 0


if __name__ == "__main__":
    # The summary uses → and ·; a redirected Windows console would otherwise encode as cp1252.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(asyncio.run(_main(sys.argv[1:])))
