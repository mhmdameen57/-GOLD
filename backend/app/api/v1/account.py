"""Paper account, trades and performance (P4-T14/16/17, P4-T25)."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import CurrentUser, RedisDep, Session, actor
from app.api.v1.execution import queue_command
from app.config import get_settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.events import publish
from app.data.types import as_utc
from app.models.backtest import BacktestRun
from app.models.execution import Execution
from app.models.signals import Signal
from app.signals.account import paper_snapshot
from app.signals.config import load_configs, load_settings
from app.signals.performance import ClosedTrade, by_strategy, equity_curve, monthly, summary
from app.signals.serialize import signal_to_dict
from app.signals.trades import (
    CloseError,
    close_manually,
    floating_pnl,
    latest_quote,
    trade_to_dict,
    trades_query,
)

router = APIRouter(tags=["account"])


def _money(v: Decimal) -> float:
    return float(round(v, 2))


@router.get("/account")
async def get_account(session: Session, redis: RedisDep) -> dict[str, Any]:
    """Paper account with the loss-limit headroom the dashboard shows (FR-RSK-03/04)."""
    now = datetime.now(UTC)
    settings = await load_settings(session)
    snap = await paper_snapshot(session, settings, now)
    quote = await latest_quote(redis, get_settings().symbol, now)
    open_trades = (await session.scalars(trades_query("open"))).all()
    floating = floating_pnl(list(open_trades), quote)

    def headroom(realized: Decimal, pct: Decimal) -> dict[str, float]:
        limit = (snap.balance - realized) * pct / Decimal(100)
        used = max(Decimal(0), -(realized + floating))
        return {
            "limit": _money(limit),
            "used": _money(used),
            "remaining": _money(max(Decimal(0), limit - used)),
            "percent": float(pct),
        }

    return {
        "mode": "paper",
        "balance": _money(snap.balance),
        "equity": _money(snap.balance + floating),
        "floating": _money(floating),
        "realized_today": _money(snap.realized_today),
        "realized_week": _money(snap.realized_week),
        "open_positions": snap.open_positions,
        "max_open_trades": settings.max_open_trades,
        "risk_percent": float(settings.risk_percent),
        "daily": headroom(snap.realized_today, settings.daily_loss_limit_percent),
        "weekly": headroom(snap.realized_week, settings.weekly_loss_limit_percent),
        "price_live": quote is not None,
    }


@router.get("/trades")
async def list_trades(
    session: Session,
    redis: RedisDep,
    state: Literal["open", "closed"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    stmt = trades_query(state)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    order = Signal.candle_time.desc() if state != "closed" else Signal.outcome_at.desc()
    rows = await session.scalars(stmt.order_by(order).offset(offset).limit(limit))
    quote = await latest_quote(redis, get_settings().symbol, datetime.now(UTC))
    return {"items": [trade_to_dict(s, quote) for s in rows], "total": total}


@router.post("/trades/{trade_id}/close")
async def close_trade(
    trade_id: uuid.UUID, session: Session, redis: RedisDep, user: CurrentUser
) -> dict[str, Any]:
    s = await session.get(Signal, trade_id)
    if s is None or s.risk_amount is None:
        raise AppError("NOT_FOUND", "Trade not found", 404)
    now = datetime.now(UTC)
    quote = await latest_quote(redis, s.symbol, now)
    try:
        r = close_manually(s, quote, now)
    except CloseError as exc:
        raise AppError(exc.code, str(exc), 409) from exc
    execution = await session.scalar(
        select(Execution).where(
            Execution.signal_id == s.id, Execution.status.in_(("open", "partial"))
        )
    )
    if execution is not None:  # a real position: the execution worker closes it at the broker
        await queue_command(
            redis, {"op": "close", "execution_id": str(execution.id), "actor": actor(user)}
        )
    await audit(
        session,
        actor=actor(user),
        action="trade.closed_manually",
        entity="signal",
        entity_id=str(s.id),
        reason="manual",
        payload={"result_r": round(r, 4), "quote": quote},
    )
    await session.commit()
    await session.refresh(s)
    trade = trade_to_dict(s)
    await publish(redis, "trades", "trade.closed", trade)
    await publish(redis, "signals", "signal.updated", signal_to_dict(s))
    return trade


@router.get("/performance")
async def get_performance(
    session: Session,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
) -> dict[str, Any]:
    settings = await load_settings(session)
    balance = float(settings.account_balance)
    stmt = trades_query("closed").where(Signal.outcome_at.is_not(None))
    if from_:
        stmt = stmt.where(Signal.outcome_at >= as_utc(from_))
    if to:
        stmt = stmt.where(Signal.outcome_at <= as_utc(to))
    rows = (await session.scalars(stmt.order_by(Signal.outcome_at))).all()
    trades = [
        ClosedTrade(
            closed_at=as_utc(s.outcome_at),  # type: ignore[arg-type]
            pnl=round((s.result_r or 0) * float(s.risk_amount or 0), 2),
            r=s.result_r or 0.0,
            strategy=s.strategy,
            direction=s.direction,
        )
        for s in rows
    ]
    start = as_utc(from_) if from_ else (trades[0].closed_at if trades else datetime.now(UTC))
    strategies = by_strategy(trades)
    return {
        "mode": "paper",
        "initial_balance": balance,
        "summary": summary(trades, balance),
        "equity": equity_curve(trades, balance, start),
        "monthly": monthly(trades, balance),
        "by_strategy": list(strategies.values()),
        "comparison": await _comparison(session, strategies),
    }


async def _comparison(session: Session, live: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Live (paper) results next to the latest finished backtest of the same strategy."""
    configs = await load_configs(session)
    names = sorted({*live, *(n for n, c in configs.items() if c.enabled)})
    out = []
    for name in names:
        run = await session.scalar(
            select(BacktestRun)
            .where(BacktestRun.strategy == name, BacktestRun.status == "done")
            .order_by(BacktestRun.finished_at.desc())
            .limit(1)
        )
        m = (run.metrics or {}) if run else {}
        out.append(
            {
                "strategy": name,
                "live": live.get(name),
                "backtest": (
                    {
                        "run_id": str(run.id),
                        "mode": run.mode,
                        "trades": m.get("trades"),
                        "win_rate": m.get("win_rate"),
                        "profit_factor": m.get("profit_factor"),
                        "avg_r": m.get("avg_r"),
                    }
                    if run
                    else None
                ),
            }
        )
    return out
