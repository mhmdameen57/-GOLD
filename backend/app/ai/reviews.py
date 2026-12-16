"""AI review records (app.ai.trader): counterfactual outcomes and the selection report.

    python -m app.ai.reviews [--strategy ai_scalper] [--since 2026-10-01]

Every proposal of an AI-reviewed strategy is stored in `ai_reviews`, whatever the model said.
On each M1 close the RULE proposal of every pending row is followed like a paper signal (same
fills, spread and partial exit as app.signals.outcomes), so each row ends with the R the rule
alone would have made. The report compares those R between the rows the model entered and the
rows it skipped: if the model selects well, its entries beat its skips on the same levels. The
levels it changed are judged on the signals themselves (same strategy, timeframe and candle).
The rule proposal is followed with the strategy's own exits (time stop, trailing after TP1) as
its signals and live trades are (S0-1); the difference comes with a bootstrap interval (S0-3).
"""

import argparse
import asyncio
import sys
from datetime import datetime
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import TF_DELTA, as_utc
from app.models.ai import AiReview
from app.models.signals import Signal
from app.signals.outcomes import OutcomeState
from app.signals.tracking import advance, fix_exit_rules

DECISIONS = ("enter", "skip", "unavailable")


async def update_review_outcomes(session: AsyncSession, symbol: str, now: datetime) -> int:
    """Advance every pending review's rule proposal; returns how many were resolved."""
    pending = (
        await session.scalars(
            select(AiReview).where(AiReview.symbol == symbol, AiReview.outcome == "pending")
        )
    ).all()
    resolved = 0
    for r in pending:
        state = OutcomeState.from_dict(r.outcome_state)
        if state.entry is None:  # the strategy's exits, as its signals are followed (S0-1)
            fix_exit_rules(state, r.strategy)
        fed, resolution = await advance(
            session,
            symbol,
            state,
            direction=r.direction,
            stop_loss=float(r.setup["stop_loss"]),
            take_profits=[float(t) for t in r.setup["take_profits"]],
            signal_close=as_utc(r.candle_time) + TF_DELTA[r.timeframe],  # type: ignore[index]
            now=now,
        )
        if not fed:
            continue
        r.outcome_state = state.to_dict()
        if resolution:
            r.outcome, r.result_r = resolution.outcome, resolution.result_r
            r.outcome_at = datetime.fromisoformat(state.last_time) if state.last_time else now
            resolved += 1
    await session.commit()
    return resolved


def _group(results: list[float]) -> dict[str, Any]:
    wins = sum(r for r in results if r > 0)
    losses = -sum(r for r in results if r < 0)
    return {
        "resolved": len(results),
        "win_rate": round(sum(r > 0 for r in results) / len(results), 3) if results else None,
        "avg_r": round(sum(results) / len(results), 3) if results else None,
        "profit_factor": round(wins / losses, 2) if losses else None,
    }


def bootstrap_edge(
    enter: list[float], skip: list[float], runs: int = 2000, seed: int = 0
) -> tuple[float, float] | None:
    """95 % interval of mean(enter) - mean(skip), resampling each group (S0-3): a difference
    whose interval holds 0 may be luck. None with fewer than 2 results on either side."""
    if len(enter) < 2 or len(skip) < 2:
        return None
    rng = np.random.default_rng(seed)
    e, s = np.asarray(enter, dtype=float), np.asarray(skip, dtype=float)
    diffs = rng.choice(e, (runs, len(e))).mean(axis=1) - rng.choice(s, (runs, len(s))).mean(axis=1)
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return round(float(lo), 3), round(float(hi), 3)


CONFIDENCE_BUCKETS = ((0.0, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 1.01))
REACHED_TP1 = ("tp1", "tp2", "be")  # be: after TP1, the rest back at the entry


def _resolved(r: AiReview) -> bool:
    return r.outcome not in ("pending", "none") and r.result_r is not None


async def selection_report(
    session: AsyncSession,
    strategy: str | None = None,
    since: datetime | None = None,
    prompt_version: str | None = None,
) -> dict[str, Any]:
    """Rule-proposal R by the model's decision, the difference entered − skipped with its
    bootstrap interval, the entries by the model's confidence and how well calibrated that
    confidence is (Brier, on "TP1 before the stop"), and the R of the signals the entries
    became: the levels that traded (S0-2)."""
    q = select(AiReview)
    if strategy:
        q = q.where(AiReview.strategy == strategy)
    if since:
        q = q.where(AiReview.candle_time >= since)
    rows = [
        r
        for r in (await session.scalars(q)).all()
        if prompt_version is None or (r.setup or {}).get("prompt_version") == prompt_version
    ]
    out: dict[str, Any] = {"reviews": len(rows), "by_decision": {}}
    done: dict[str, list[float]] = {}
    for d in DECISIONS:
        mine = [r for r in rows if r.decision == d]
        done[d] = [float(r.result_r) for r in mine if _resolved(r)]  # type: ignore[arg-type]
        out["by_decision"][d] = {"reviews": len(mine), **_group(done[d])}
    enter, skip = out["by_decision"]["enter"]["avg_r"], out["by_decision"]["skip"]["avg_r"]
    out["selection_edge_r"] = (
        round(enter - skip, 3) if enter is not None and skip is not None else None
    )
    out["selection_edge_ci95"] = bootstrap_edge(done["enter"], done["skip"])

    rated = [r for r in rows if r.decision in ("enter", "skip") and _resolved(r)]
    out["by_confidence"] = [
        {
            "range": [lo, min(hi, 1.0)],
            **_group([float(r.result_r) for r in rated if lo <= (r.confidence or 0) < hi]),  # type: ignore[arg-type]
        }
        for lo, hi in CONFIDENCE_BUCKETS
    ]
    errors = [
        (float(r.confidence) - (1.0 if r.outcome in REACHED_TP1 else 0.0)) ** 2
        for r in rated
        if r.confidence is not None
    ]
    out["brier"] = round(sum(errors) / len(errors), 3) if errors else None

    traded: list[float] = []
    for r in rows:
        if r.decision != "enter":
            continue
        sig = await session.scalar(
            select(Signal).where(
                Signal.strategy == r.strategy,
                Signal.timeframe == r.timeframe,
                Signal.candle_time == r.candle_time,
            )
        )
        if sig is not None and sig.outcome not in ("pending", "none") and sig.result_r is not None:
            traded.append(float(sig.result_r))
    out["entered_signals"] = _group(traded)
    return out


async def _main(argv: list[str] | None = None) -> int:
    from app.db import get_sessionmaker

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--since", default=None, help="ISO date, e.g. 2026-10-01")
    parser.add_argument("--prompt-version", default=None, help="only reviews of these instructions")
    args = parser.parse_args(argv)
    since = as_utc(datetime.fromisoformat(args.since)) if args.since else None
    async with get_sessionmaker()() as s:
        report = await selection_report(s, args.strategy, since, args.prompt_version)
    print(f"reviews: {report['reviews']}")
    print(f"{'decision':<12}{'reviews':>8}{'resolved':>10}{'win %':>8}{'avg R':>8}{'PF':>7}")
    for d, g in report["by_decision"].items():
        win = f"{g['win_rate'] * 100:.0f}" if g["win_rate"] is not None else "-"
        avg = f"{g['avg_r']:+.2f}" if g["avg_r"] is not None else "-"
        pf = f"{g['profit_factor']:.2f}" if g["profit_factor"] is not None else "-"
        print(f"{d:<12}{g['reviews']:>8}{g['resolved']:>10}{win:>8}{avg:>8}{pf:>7}")
    edge = report["selection_edge_r"]
    print(f"selection edge (enter − skip, rule levels): {edge:+.3f} R" if edge is not None else
          "selection edge: not enough resolved reviews yet")  # fmt: skip
    if (ci := report["selection_edge_ci95"]) is not None:
        verdict = "above 0" if ci[0] > 0 else ("below 0" if ci[1] < 0 else "holds 0: may be luck")
        print(f"  95% interval {ci[0]:+.3f} … {ci[1]:+.3f} R ({verdict})")
    print("by the model's confidence (rule levels):")
    for b in report["by_confidence"]:
        avg = f"{b['avg_r']:+.2f}" if b["avg_r"] is not None else "-"
        print(
            f"  {b['range'][0]:.1f}-{b['range'][1]:.1f}: {b['resolved']:>4} resolved, avg R {avg}"
        )
    brier = report["brier"]
    print(f"Brier (TP1 before the stop): {brier}" if brier is not None else "Brier: -")
    g = report["entered_signals"]
    avg = f"{g['avg_r']:+.2f}" if g["avg_r"] is not None else "-"
    print(f"entered, at the levels that traded: {g['resolved']} resolved, avg R {avg}, "
          f"PF {g['profit_factor']}")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
