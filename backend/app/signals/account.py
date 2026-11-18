"""Paper account (P3): the account state the risk manager sees until a broker is connected (P5).

Every approved signal is a paper trade sized with `lots`/`risk_amount`; its virtual outcome
(in R) becomes P/L = result_r × risk_amount. This makes the daily/weekly loss limits and the
max-open-trades rule real in signals-only mode. Floating P/L is not marked to market (0).
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import as_utc
from app.models.signals import EngineSettings, Signal
from app.risk.limits import AccountSnapshot, trading_day_start, trading_week_start

PAPER_STATUSES = ("active", "expired", "executed", "open", "partially_closed", "closed")


async def paper_snapshot(
    session: AsyncSession, settings: EngineSettings, now: datetime
) -> AccountSnapshot:
    rows = (
        await session.execute(
            select(
                Signal.status,
                Signal.outcome,
                Signal.result_r,
                Signal.risk_amount,
                Signal.outcome_at,
            ).where(Signal.status.in_(PAPER_STATUSES), Signal.risk_amount.is_not(None))
        )
    ).all()
    day, week = trading_day_start(now), trading_week_start(now)
    total = today = this_week = Decimal(0)
    open_positions = 0
    for status, outcome, result_r, risk, outcome_at in rows:
        if outcome == "pending":
            # A "closed" signal's broker position is gone even while its paper outcome is
            # still followed; counting it blocked new trades (RISK_MAX_OPEN, 2026-10-07).
            open_positions += status != "closed"
            continue
        pnl = Decimal(str(result_r or 0)) * Decimal(str(risk))
        total += pnl
        if outcome_at is not None:
            at = as_utc(outcome_at)
            if at >= week:
                this_week += pnl
            if at >= day:
                today += pnl
    return AccountSnapshot(
        balance=Decimal(str(settings.account_balance)) + total,
        realized_today=today,
        realized_week=this_week,
        floating=Decimal(0),
        open_positions=open_positions,
    )
