"""Robustness report: is a backtest result a real edge or luck? (strategy research, step 0)

Every check answers one question, and its pass mark is fixed here, before any result is seen:

- by year         – does it work in most years, or did one year carry everything?
- plateau         – do nearby parameter values also work, or only this exact point?
- cost stress     – does it survive doubled spread, commission and slippage?
- Monte Carlo     – how deep could the drawdown get with another ordering/sample of the trades?
- random direction – same entry moments and exits, direction chosen by a coin: does the real
                    strategy beat that, i.e. is its *direction* worth anything?

The last `holdout_months` of the period are kept out of all of it (development data only) and
are evaluated once, with `final=True`, for the final verdict. Each run is appended to an
experiment log so the number of attempts per strategy is visible: the more attempts, the more a
good result may be luck.

    python -m app.backtest.robustness london_breakout --from 2022-01-01 --to 2026-09-19 \\
        --params '{"window_start": 8}' --hypothesis "London liquidity breaks the Asian range"
"""

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from pydantic import ValidationError

from app.backtest.costs import CostModel
from app.backtest.engine import BacktestResult, EngineConfig, Trade, run_backtest
from app.backtest.metrics import compute_metrics, equity_from_trades
from app.risk.sizing import XAUUSD
from app.strategies import REGISTRY
from app.strategies.base import BarContext, Strategy, Vote

EXPERIMENT_LOG = Path(__file__).resolve().parents[3] / "docs" / "research" / "experiments.jsonl"


@dataclass(frozen=True)
class Criteria:
    """Pass marks, declared up front (docs/research/trading-schools.md §3)."""

    min_trades: int = 30
    min_positive_years: float = 0.6  # share of years with trades that ended positive
    min_plateau: float = 0.7  # share of neighbouring parameter sets with PF >= 1
    min_pf_double_costs: float = 1.0
    max_mc_drawdown_p95: float = 25.0  # % of the starting balance
    max_random_p_value: float = 0.05


# --- Individual checks -----------------------------------------------------------------------


def _pf(trades: list[Trade]) -> float | None:
    wins = sum(t.pnl for t in trades if t.pnl > 0)
    losses = -sum(t.pnl for t in trades if t.pnl <= 0)
    return round(wins / losses, 3) if losses > 0 else None


def by_year(trades: list[Trade], initial_balance: float) -> list[dict[str, Any]]:
    """Each year measured against the balance the account really had when the year began.
    The backtest compounds, so a late year's dollars are larger: against the *starting*
    balance its drawdown and return would look several times worse than they were."""
    groups: dict[int, list[Trade]] = defaultdict(list)
    for t in trades:
        groups[t.exit_time.year].append(t)
    out = []
    balance = initial_balance
    for year in sorted(groups):
        items = groups[year]
        equity = equity_from_trades(items, balance, items[0].entry_time)
        m = compute_metrics(items, equity, balance)
        out.append(
            {
                "year": year,
                "trades": m.trades,
                "start_balance": round(balance, 2),
                "net": round(m.net_profit, 2),
                "return_pct": round(m.return_pct, 2),
                "net_r": round(sum(t.r_multiple for t in items), 2),
                "profit_factor": m.profit_factor and round(m.profit_factor, 3),
                "win_rate": m.win_rate and round(m.win_rate, 3),
                "max_drawdown_pct": round(m.max_drawdown_pct, 2),
            }
        )
        balance += m.net_profit
    return out


def neighbours(strategy_cls: type[Strategy], params: dict[str, Any]) -> list[dict[str, Any]]:
    """Every numeric parameter moved one step each way (ints ±1, floats ±20 %), one at a time.
    Combinations the strategy rejects as invalid are skipped."""
    base = strategy_cls.Params(**params).model_dump()
    out = []
    for key, value in base.items():
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        steps = [value - 1, value + 1] if isinstance(value, int) else [value * 0.8, value * 1.2]
        for new in steps:
            candidate = {**base, key: round(new, 4) if isinstance(new, float) else new}
            try:
                strategy_cls.Params(**candidate)
            except ValidationError:
                continue
            out.append({"param": key, "value": candidate[key], "params": candidate})
    return out


def monte_carlo(
    trades: list[Trade],
    initial_balance: float,
    risk_percent: float,
    runs: int = 2000,
    seed: int = 7,
    block: int | None = None,
) -> dict[str, Any]:
    """The spread of outcomes the same edge could give, in another order and sample.

    Resamples each trade's R-multiple (its result in units of the risk taken), not its dollars:
    the backtest compounds, so a trade's dollars depend on when it happened, and a late loss
    from a grown account replayed early would count several times its real weight. Each sampled
    path is rebuilt at `risk_percent` of the current balance, as the engine sizes trades.

    Circular block bootstrap: runs of `block` consecutive trades are drawn together, so losing
    streaks (a market regime the strategy does not suit) survive the resampling. Default block:
    the cube root of the trade count, at least 2."""
    r = np.array([t.r_multiple for t in trades], dtype=float)
    n = len(r)
    if n == 0:
        return {"runs": 0}
    b = min(n, block or max(2, round(n ** (1 / 3))))
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n, size=(runs, -(-n // b)))
    idx = ((starts[:, :, None] + np.arange(b)) % n).reshape(runs, -1)[:, :n]
    growth = np.maximum(1 + r[idx] * risk_percent / 100, 0.0)  # a balance cannot go below 0
    equity = initial_balance * np.cumprod(growth, axis=1)
    peak = np.maximum.accumulate(np.maximum(equity, initial_balance), axis=1)
    drawdown = ((peak - equity) / peak).max(axis=1) * 100
    total = (equity[:, -1] / initial_balance - 1) * 100
    return {
        "runs": runs,
        "method": "r_multiple_block_bootstrap",
        "risk_percent": risk_percent,
        "block": b,
        "max_drawdown_p50": round(float(np.percentile(drawdown, 50)), 2),
        "max_drawdown_p95": round(float(np.percentile(drawdown, 95)), 2),
        "return_p05": round(float(np.percentile(total, 5)), 2),
        "return_p50": round(float(np.percentile(total, 50)), 2),
        "probability_of_loss": round(float((total < 0).mean()), 3),
    }


class RandomDirection:
    """The wrapped strategy's own entry moments, stops and targets, with the direction decided by
    a coin (the stop/targets are mirrored around the entry). Isolates the value of *direction*."""

    def __init__(self, strategy: Strategy, seed: int) -> None:
        self.strategy = strategy
        self.rng = np.random.default_rng(seed)
        # the same exits as the real run
        self.trail_after_tp1 = bool(getattr(strategy, "trail_after_tp1", False))

    def candidates(self, features: pd.DataFrame) -> Any:
        return self.strategy.candidates(features)

    def evaluate(self, ctx: BarContext) -> Vote | None:
        vote = self.strategy.evaluate(ctx)
        if vote is None or self.rng.random() < 0.5:
            return vote
        e = vote.entry
        return replace(
            vote,
            direction="SELL" if vote.direction == "BUY" else "BUY",
            stop_loss=2 * e - vote.stop_loss,
            take_profits=tuple(2 * e - tp for tp in vote.take_profits),
        )


def random_direction_test(
    strategy: Strategy,
    features: pd.DataFrame,
    costs: CostModel,
    config: EngineConfig,
    start: pd.Timestamp,
    end: pd.Timestamp,
    actual_net: float,
    runs: int = 100,
) -> dict[str, Any]:
    nets = []
    for seed in range(runs):
        wrapped = cast(Strategy, RandomDirection(strategy, seed))
        res = run_backtest(wrapped, features, costs, config, start=start, end=end)
        nets.append(sum(t.pnl for t in res.trades))
    arr = np.array(nets)
    return {
        "runs": runs,
        "random_net_p50": round(float(np.median(arr)), 2),
        "random_net_p95": round(float(np.percentile(arr, 95)), 2),
        # Share of coin-flip runs that did at least as well: small = direction adds value.
        "p_value": round(float((arr >= actual_net).mean()), 3),
    }


def doubled(costs: CostModel) -> CostModel:
    return replace(
        costs,
        spread_normal=costs.spread_normal * 2,
        spread_wide=costs.spread_wide * 2,
        commission_per_lot=costs.commission_per_lot * 2,
        max_slippage=costs.max_slippage * 2,
        swap_long_pct=costs.swap_long_pct * 2,
        swap_short_pct=costs.swap_short_pct * 2,
    )


# --- The report ------------------------------------------------------------------------------


def capital_needs(res: BacktestResult, risk_percent: float) -> dict[str, Any]:
    """Can a small account trade this? At the broker's minimum lot (0.01 = 1 oz of gold), a
    stop of $d risks $d; the account needs d / risk% to take it without over-risking."""
    stops = np.array([abs(t.entry_price - t.stop_loss) for t in res.trades], dtype=float)
    too_small = res.skipped.get("below_min_lot", 0)
    if not len(stops):
        return {"median_stop": None, "min_balance_median": None, "skipped_min_lot": too_small}
    min_lot_oz = float(XAUUSD.min_lot * XAUUSD.contract_size)

    def need(d: float) -> float:
        return round(float(d) * min_lot_oz / (risk_percent / 100), 0)

    return {
        "median_stop": round(float(np.median(stops)), 2),
        "p90_stop": round(float(np.percentile(stops, 90)), 2),
        "min_balance_median": need(np.median(stops)),
        "min_balance_p90": need(np.percentile(stops, 90)),
        "skipped_min_lot": too_small,
        "skipped_share": round(too_small / max(res.signals, 1), 3),
    }


def _summary(res: BacktestResult) -> dict[str, Any]:
    m = compute_metrics(res.trades, res.equity, res.initial_balance, res.marked)
    return {
        "trades": m.trades,
        "net_profit": round(m.net_profit, 2),
        "return_pct": round(m.return_pct, 2),
        "profit_factor": m.profit_factor and round(m.profit_factor, 3),
        "win_rate": m.win_rate and round(m.win_rate, 3),
        "avg_r": m.avg_r and round(m.avg_r, 3),
        "max_drawdown_pct": round(m.max_drawdown_pct, 2),
    }


def analyze(
    strategy_name: str,
    params: dict[str, Any],
    frames: dict[str, pd.DataFrame],
    start: datetime,
    end: datetime,
    *,
    holdout_months: int = 6,
    final: bool = False,
    costs: CostModel | None = None,
    config: EngineConfig | None = None,
    random_runs: int = 100,
    criteria: Criteria | None = None,
) -> dict[str, Any]:
    costs = costs or CostModel()
    config = config or EngineConfig()
    criteria = criteria or Criteria()
    cls = REGISTRY[strategy_name]
    config = replace(config, **cls.engine_overrides)
    s = pd.Timestamp(start)
    e_all = pd.Timestamp(end)
    e = e_all - pd.DateOffset(months=holdout_months) if holdout_months else e_all

    strategy = cls(params)
    features = strategy.prepare(frames)  # type: ignore[arg-type]
    base = run_backtest(strategy, features, costs, config, start=s, end=e)
    summary = _summary(base)

    years = by_year(base.trades, config.initial_balance)
    active = [y for y in years if y["trades"]]
    positive_share = sum(1 for y in active if y["net"] > 0) / len(active) if active else 0.0

    plateau_rows = []
    base_key = [(t.entry_time, round(t.pnl, 6)) for t in base.trades]
    for n in neighbours(cls, params):
        alt = cls(n["params"])
        res = run_backtest(alt, alt.prepare(frames), costs, config, start=s, end=e)  # type: ignore[arg-type]
        plateau_rows.append(
            {
                "param": n["param"],
                "value": n["value"],
                "profit_factor": _pf(res.trades),
                # A parameter this configuration ignores (e.g. targets under a trailing exit)
                # reproduces the base run exactly: it proves nothing, so it is not counted.
                "no_effect": [(t.entry_time, round(t.pnl, 6)) for t in res.trades] == base_key,
            }
        )
    counted = [r for r in plateau_rows if not r["no_effect"]]
    ok_neighbours = [r for r in counted if (r["profit_factor"] or 0) >= 1.0]
    plateau_share = len(ok_neighbours) / len(counted) if counted else 0.0

    stressed = _summary(run_backtest(strategy, features, doubled(costs), config, start=s, end=e))
    mc = monte_carlo(base.trades, config.initial_balance, config.risk_percent)
    rnd = random_direction_test(
        strategy, features, costs, config, s, e, summary["net_profit"], random_runs
    )

    checks = {
        "enough_trades": summary["trades"] >= criteria.min_trades,
        "positive_years": positive_share >= criteria.min_positive_years,
        "parameter_plateau": plateau_share >= criteria.min_plateau,
        "double_costs": (stressed["profit_factor"] or 0) >= criteria.min_pf_double_costs,
        "monte_carlo_drawdown": mc.get("max_drawdown_p95", 999) <= criteria.max_mc_drawdown_p95,
        "beats_random_direction": rnd["p_value"] <= criteria.max_random_p_value,
    }
    report: dict[str, Any] = {
        "strategy": strategy_name,
        "params": strategy.params.model_dump(),
        "development_period": [s.date().isoformat(), e.date().isoformat()],
        "holdout_period": [e.date().isoformat(), e_all.date().isoformat()]
        if holdout_months
        else None,
        "criteria": asdict(criteria),
        "costs": costs.to_dict(),
        "summary": summary,
        "capital": capital_needs(base, config.risk_percent),
        "by_year": years,
        "positive_year_share": round(positive_share, 3),
        "plateau": plateau_rows,
        "plateau_share": round(plateau_share, 3),
        "double_costs": stressed,
        "monte_carlo": mc,
        "random_direction": rnd,
        "checks": checks,
        "robust": all(checks.values()),
    }
    if final and holdout_months:
        held = run_backtest(strategy, features, costs, config, start=e, end=e_all)
        report["holdout"] = _summary(held)
    return report


def log_experiment(report: dict[str, Any], hypothesis: str, path: Path = EXPERIMENT_LOG) -> int:
    """Append the run to the experiment log; returns how many runs this strategy now has.

    Pre-registration rows ("kind": "preregistration": hypothesis, parameters and pass marks
    written before any run) are not runs, so they do not count as trials."""
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = 0
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("strategy") == report["strategy"] and row.get("kind") != "preregistration":
                previous += 1
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "strategy": report["strategy"],
        "hypothesis": hypothesis,
        "params": report["params"],
        "development_period": report["development_period"],
        "holdout_used": "holdout" in report,
        "holdout_period": report.get("holdout_period") if "holdout" in report else None,
        "summary": report["summary"],
        "checks": report["checks"],
        "robust": report["robust"],
        "trial": previous + 1,
    }
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return previous + 1


def holdout_period(start: datetime, end: datetime, holdout_months: int) -> tuple[str, str]:
    """The held-out months at the end of [start, end], as ISO dates (as analyze reports them)."""
    e_all = pd.Timestamp(end)
    return (
        e_all - pd.DateOffset(months=holdout_months)
    ).date().isoformat(), e_all.date().isoformat()


def holdout_seen(
    strategy: str, period: tuple[str, str], path: Path = EXPERIMENT_LOG
) -> dict[str, Any] | None:
    """An earlier logged run that already evaluated (part of) this holdout for `strategy`.

    The holdout is worth something only the first time it is looked at: once a result on it has
    been seen, changing the strategy and looking again makes it development data (B12: --final
    was not locked). An old entry that does not say which months it used counts as overlapping."""
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("strategy") != strategy or not entry.get("holdout_used"):
            continue
        used = entry.get("holdout_period")
        if used is None or (used[0] < period[1] and period[0] < used[1]):
            return cast(dict[str, Any], entry)
    return None


def format_report(r: dict[str, Any], trial: int) -> str:
    mark = {True: "PASS", False: "FAIL"}
    s = r["summary"]
    lines = [
        f"\n{r['strategy']}  development {r['development_period'][0]} → "
        f"{r['development_period'][1]}  (trial #{trial} for this strategy)",
        f"  trades {s['trades']}  PF {s['profit_factor']}  win {s['win_rate']}  "
        f"avgR {s['avg_r']}  net ${s['net_profit']:,.0f}  maxDD {s['max_drawdown_pct']}%",
        "  by year: "
        + "  ".join(f"{y['year']}:{y['net']:+,.0f}({y['trades']})" for y in r["by_year"]),
        f"  plateau: {r['plateau_share']:.0%} of "
        f"{sum(1 for p in r['plateau'] if not p['no_effect'])} neighbours PF>=1  "
        + " ".join(
            f"{p['param']}={p['value']}:{p['profit_factor']}"
            for p in r["plateau"]
            if (p["profit_factor"] or 0) < 1 and not p["no_effect"]
        ),
        f"  double costs: PF {r['double_costs']['profit_factor']}  "
        f"net ${r['double_costs']['net_profit']:,.0f}",
        f"  monte carlo: maxDD p50 {r['monte_carlo'].get('max_drawdown_p50')}%  "
        f"p95 {r['monte_carlo'].get('max_drawdown_p95')}%  "
        f"P(loss) {r['monte_carlo'].get('probability_of_loss')}",
        f"  random direction: p={r['random_direction']['p_value']}  "
        f"(coin-flip net p50 ${r['random_direction']['random_net_p50']:,.0f}, "
        f"p95 ${r['random_direction']['random_net_p95']:,.0f})",
        f"  capital: median stop ${r['capital'].get('median_stop')} -> min account "
        f"${r['capital'].get('min_balance_median')} (p90 ${r['capital'].get('min_balance_p90')}) "
        f"| skipped for min lot: {r['capital'].get('skipped_min_lot')}",
        "  checks: " + "  ".join(f"{k}={mark[v]}" for k, v in r["checks"].items()),
        f"  ROBUST: {'YES' if r['robust'] else 'NO'}",
    ]
    if "holdout" in r:
        h = r["holdout"]
        lines.append(
            f"  HOLDOUT {r['holdout_period'][0]} → {r['holdout_period'][1]}: trades "
            f"{h['trades']} PF {h['profit_factor']} net ${h['net_profit']:,.0f} "
            f"maxDD {h['max_drawdown_pct']}%"
        )
    return "\n".join(lines)


async def _main(argv: list[str]) -> int:
    from app.backtest.runner import load_frames, warmup_margin
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.backtest.robustness")
    parser.add_argument("strategy", choices=sorted(REGISTRY))
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", default=None)
    parser.add_argument("--params", default="{}")
    parser.add_argument("--hypothesis", required=True, help="why it should work, in one line")
    parser.add_argument("--holdout-months", type=int, default=6)
    parser.add_argument("--final", action="store_true", help="also evaluate the holdout (once!)")
    parser.add_argument("--random-runs", type=int, default=100)
    parser.add_argument("--risk", type=float, default=1.0)
    parser.add_argument("--balance", type=float, default=10_000.0, help="starting account (USD)")
    parser.add_argument(
        "--exit-mode", choices=["partial", "tp1", "tp2", "trail"], default="partial"
    )
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--out", default=None)
    parser.add_argument("--no-log", action="store_true", help="do not record in experiments.jsonl")
    parser.add_argument(
        "--swap-long", type=float, default=CostModel.swap_long_pct, help="%% a year, + = cost"
    )
    parser.add_argument(
        "--swap-short", type=float, default=CostModel.swap_short_pct, help="%% a year, + = cost"
    )
    args = parser.parse_args(argv)

    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else datetime.now(UTC)
    if args.final:
        if args.no_log:
            parser.error("--final is always recorded in experiments.jsonl: drop --no-log")
        if not args.holdout_months:
            parser.error("--final needs a holdout (--holdout-months > 0)")
        period = holdout_period(start, end, args.holdout_months)
        if seen := holdout_seen(args.strategy, period):
            print(
                f"REFUSED: the holdout {period[0]} → {period[1]} overlaps months already "
                f"evaluated for {args.strategy} on {seen.get('time')} (trial #{seen.get('trial')}, "
                f"{seen.get('holdout_period') or 'months not recorded'}). A second look turns "
                "it into development data: wait for new months after the last holdout and "
                "evaluate those.",
                file=sys.stderr,
            )
            return 2
    cls = REGISTRY[args.strategy]
    async with get_sessionmaker()() as session:
        frames = await load_frames(
            session,
            args.symbol,
            (cls.timeframe, *cls.higher_timeframes),
            start,
            end,
            events=cls.needs_events,
            warmup=warmup_margin(cls),
        )
    await dispose_engine()
    report = await asyncio.to_thread(
        analyze,
        args.strategy,
        json.loads(args.params),
        frames,  # type: ignore[arg-type]
        start,
        end,
        holdout_months=args.holdout_months,
        final=args.final,
        config=EngineConfig(
            initial_balance=args.balance, risk_percent=args.risk, exit_mode=args.exit_mode
        ),
        random_runs=args.random_runs,
        costs=CostModel(swap_long_pct=args.swap_long, swap_short_pct=args.swap_short),
    )
    trial = 0 if args.no_log else log_experiment(report, args.hypothesis)
    print(format_report(report, trial))
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")  # noqa: ASYNC240
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(asyncio.run(_main(sys.argv[1:])))
