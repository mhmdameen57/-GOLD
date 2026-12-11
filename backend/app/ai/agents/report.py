"""Agents committee: counterfactual outcomes and the selection report.

    python -m app.ai.agents.report [--strategy london_breakout] [--since 2026-12-11]

Every verdict in `agent_reviews` keeps the signal's own levels. On each M1 close those levels
are followed like a paper signal (app.signals.tracking.advance), whatever the verdict, so a
vetoed signal still gets the R it would have made. The report compares the judge's enter and
skip groups on those R (the selection edge), and for each analyst the trades it supported
(score > 0) against the ones it did not. Gate mode is worth turning on only when the skips are
clearly the losers over a meaningful number of resolved trades (100+).
"""

import argparse
import asyncio
import sys
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.stages import ANALYSTS, STAGES
from app.ai.reviews import _group
from app.data.types import TF_DELTA, as_utc
from app.models.ai import AgentReview
from app.signals.outcomes import OutcomeState
from app.signals.tracking import advance

DECISIONS = ("enter", "skip", "unavailable")


async def update_agent_outcomes(session: AsyncSession, symbol: str, now: datetime) -> int:
    """Advance every pending verdict's levels; returns how many were resolved."""
    pending = (
        await session.scalars(
            select(AgentReview).where(
                AgentReview.symbol == symbol, AgentReview.outcome == "pending"
            )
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


def _resolved(rows: list[AgentReview]) -> list[float]:
    return [
        float(r.result_r)
        for r in rows
        if r.outcome not in ("pending", "none") and r.result_r is not None
    ]


async def committee_report(
    session: AsyncSession, strategy: str | None = None, since: datetime | None = None
) -> dict[str, Any]:
    q = select(AgentReview)
    if strategy:
        q = q.where(AgentReview.strategy == strategy)
    if since:
        q = q.where(AgentReview.candle_time >= since)
    rows = list((await session.scalars(q)).all())
    out: dict[str, Any] = {"reviews": len(rows), "by_decision": {}, "analysts": {}, "stages": {}}
    for d in DECISIONS:
        mine = [r for r in rows if r.decision == d]
        out["by_decision"][d] = {"reviews": len(mine), **_group(_resolved(mine))}
    enter, skip = out["by_decision"]["enter"]["avg_r"], out["by_decision"]["skip"]["avg_r"]
    out["selection_edge_r"] = (
        round(enter - skip, 3) if enter is not None and skip is not None else None
    )
    for stage in ANALYSTS:
        support: list[AgentReview] = []
        against: list[AgentReview] = []
        for r in rows:
            st = (r.stages or {}).get(stage) or {}
            score = (st.get("answer") or {}).get("score") if st.get("ok") else None
            if score is None:
                continue
            (support if float(score) > 0 else against).append(r)
        out["analysts"][stage] = {
            "supported": {"reviews": len(support), **_group(_resolved(support))},
            "not_supported": {"reviews": len(against), **_group(_resolved(against))},
        }
    for stage in STAGES:
        answered = [r for r in rows if ((r.stages or {}).get(stage) or {}).get("ok")]
        ms = [float(r.stages[stage].get("ms") or 0) for r in answered]
        out["stages"][stage] = {
            "answered": len(answered),
            "availability": round(len(answered) / len(rows), 3) if rows else None,
            "avg_ms": round(sum(ms) / len(ms)) if ms else None,
        }
    return out


async def _main(argv: list[str] | None = None) -> int:
    from app.db import get_sessionmaker

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--since", default=None, help="ISO date, e.g. 2026-12-11")
    args = parser.parse_args(argv)
    since = as_utc(datetime.fromisoformat(args.since)) if args.since else None
    async with get_sessionmaker()() as s:
        report = await committee_report(s, args.strategy, since)

    def row(label: str, g: dict[str, Any]) -> str:
        win = f"{g['win_rate'] * 100:.0f}" if g["win_rate"] is not None else "-"
        avg = f"{g['avg_r']:+.2f}" if g["avg_r"] is not None else "-"
        pf = f"{g['profit_factor']:.2f}" if g["profit_factor"] is not None else "-"
        return f"{label:<26}{g['reviews']:>8}{g['resolved']:>10}{win:>8}{avg:>8}{pf:>7}"

    print(f"verdicts: {report['reviews']}")
    print(f"{'group':<26}{'reviews':>8}{'resolved':>10}{'win %':>8}{'avg R':>8}{'PF':>7}")
    for d, g in report["by_decision"].items():
        print(row(f"judge {d}", g))
    for stage, groups in report["analysts"].items():
        print(row(f"{stage} supported", groups["supported"]))
        print(row(f"{stage} not supported", groups["not_supported"]))
    edge = report["selection_edge_r"]
    print(f"selection edge (enter − skip): {edge:+.3f} R" if edge is not None else
          "selection edge: not enough resolved verdicts yet")  # fmt: skip
    for stage, st in report["stages"].items():
        avail = f"{st['availability'] * 100:.0f}%" if st["availability"] is not None else "-"
        print(f"  {stage:<8} answered {st['answered']:>5} ({avail}), avg {st['avg_ms']} ms")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
