"""AI review records (app.ai.trader): counterfactual outcomes and the selection report.

    python -m app.ai.reviews [--strategy ai_scalper] [--since 2026-10-01]

Every proposal of an AI-reviewed strategy is stored in `ai_reviews`, whatever the model said.
On each M1 close the RULE proposal of every pending row is followed like a paper signal (same
fills, spread and partial exit as app.signals.outcomes), so each row ends with the R the rule
alone would have made. The report compares those R between the rows the model entered and the
rows it skipped: if the model selects well, its entries beat its skips on the same levels. The
levels it changed are judged on the signals themselves (same strategy, timeframe and candle).
"""

import argparse
import asyncio
import sys
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import TF_DELTA, as_utc
from app.models.ai import AiReview
from app.signals.outcomes import OutcomeState
from app.signals.tracking import advance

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


async def selection_report(
    session: AsyncSession, strategy: str | None = None, since: datetime | None = None
) -> dict[str, Any]:
    """Rule-proposal R by the model's decision, and the difference entered − skipped."""
    q = select(AiReview)
    if strategy:
        q = q.where(AiReview.strategy == strategy)
    if since:
        q = q.where(AiReview.candle_time >= since)
    rows = (await session.scalars(q)).all()
    out: dict[str, Any] = {"reviews": len(rows), "by_decision": {}}
    for d in DECISIONS:
        mine = [r for r in rows if r.decision == d]
        done = [
            float(r.result_r)
            for r in mine
            if r.outcome not in ("pending", "none") and r.result_r is not None
        ]
        out["by_decision"][d] = {"reviews": len(mine), **_group(done)}
    enter, skip = out["by_decision"]["enter"]["avg_r"], out["by_decision"]["skip"]["avg_r"]
    out["selection_edge_r"] = (
        round(enter - skip, 3) if enter is not None and skip is not None else None
    )
    return out


async def _main(argv: list[str] | None = None) -> int:
    from app.db import get_sessionmaker

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--since", default=None, help="ISO date, e.g. 2026-10-01")
    args = parser.parse_args(argv)
    since = as_utc(datetime.fromisoformat(args.since)) if args.since else None
    async with get_sessionmaker()() as s:
        report = await selection_report(s, args.strategy, since)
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
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
