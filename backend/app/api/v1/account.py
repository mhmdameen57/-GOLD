"""Account, trades and performance (P4-T14/16/17, P4-T25): the broker account while the
execution worker is connected to one (its real executions), otherwise the paper account."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AdminUser, RedisDep, Session, actor
from app.api.v1.execution import broker_status, queue_command
from app.broker_settings import load_profile
from app.config import get_settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.events import publish
from app.data.types import as_utc
from app.execution.pending import is_resting
from app.execution.service import broker_snapshot
from app.execution.trades import broker_trade_to_dict, broker_trades_query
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


async def account_mode(redis: Redis) -> tuple[str, dict[str, Any]]:
    """("live" | "demo" | "paper", the worker's status): a broker account while the execution
    worker reports a fresh connection to one."""
    broker = await broker_status(redis)
    if broker["fresh"] and broker.get("connected") and broker.get("balance") is not None:
        return ("demo" if broker.get("demo") else "live"), broker
    return "paper", broker


@router.get("/account")
async def get_account(session: Session, redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    """The account with the loss-limit headroom the dashboard shows (FR-RSK-03/04): the broker
    account while the execution worker is connected to one, otherwise the paper account."""
    now = datetime.now(UTC)
    settings = await load_settings(session)
    quote = await latest_quote(redis, get_settings().symbol, now)
    mode, broker = await account_mode(redis)
    if mode != "paper":
        snap = await broker_snapshot(
            session, Decimal(str(broker["balance"])), Decimal(str(broker["equity"])), now
        )
        floating = snap.floating
    else:
        snap = await paper_snapshot(session, settings, now)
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
        "mode": mode,
        "broker_account": broker.get("account") if mode != "paper" else None,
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
        # Funded-account limits as the execution worker last measured them (app.risk.prop)
        "prop": broker.get("prop") if mode != "paper" else None,
    }


@router.get("/trades")
async def list_trades(
    session: Session,
    redis: RedisDep,
    _: AdminUser,
    state: Literal["open", "closed"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    mode, broker = await account_mode(redis)
    if mode != "paper":  # the real positions on the connected account
        bstmt = broker_trades_query(str(broker.get("account")), state)
        total = await session.scalar(select(func.count()).select_from(bstmt.subquery())) or 0
        border = Execution.closed_at.desc() if state == "closed" else Execution.created_at.desc()
        pairs = (await session.execute(bstmt.order_by(border).offset(offset).limit(limit))).all()
        items = [broker_trade_to_dict(e, s) for e, s in pairs]
        return {
            "items": items,
            "total": total,
            "source": "broker",
            "mode": mode,
            "account": broker.get("account"),
        }
    stmt = trades_query(state)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    order = Signal.candle_time.desc() if state != "closed" else Signal.outcome_at.desc()
    rows = await session.scalars(stmt.order_by(order).offset(offset).limit(limit))
    quote = await latest_quote(redis, get_settings().symbol, datetime.now(UTC))
    return {
        "items": [trade_to_dict(s, quote) for s in rows],
        "total": total,
        "source": "paper",
        "mode": mode,
    }


@router.get("/trades/external")
async def list_external_trades(redis: RedisDep, _: AdminUser) -> dict[str, Any]:
    """Open positions on the broker account that the platform did not open (by hand in the
    terminal, another robot), as the execution worker last saw them: shown, never managed."""
    mode, broker = await account_mode(redis)
    items = list(broker.get("external") or []) if mode != "paper" else []
    return {
        "items": items,
        "total": len(items),
        "mode": mode,
        "account": broker.get("account") if mode != "paper" else None,
    }


@router.post("/trades/{trade_id}/close")
async def close_trade(
    trade_id: uuid.UUID, session: Session, redis: RedisDep, user: AdminUser
) -> dict[str, Any]:
    s = await session.get(Signal, trade_id)
    if s is None:
        raise AppError("NOT_FOUND", "Trade not found", 404)
    now = datetime.now(UTC)
    quote = await latest_quote(redis, s.symbol, now)
    execution = await session.scalar(
        select(Execution).where(
            Execution.signal_id == s.id, Execution.status.in_(("open", "partial", "pending"))
        )
    )
    if execution is not None and is_resting(execution):  # a LIMIT/STOP order not filled yet
        await queue_command(
            redis, {"op": "cancel", "execution_id": str(execution.id), "actor": actor(user)}
        )
        await audit(
            session,
            actor=actor(user),
            action="trade.cancel_requested",
            entity="signal",
            entity_id=str(s.id),
            payload={"execution_id": str(execution.id), "order": execution.ticket},
        )
        await session.commit()
        return broker_trade_to_dict(execution, s) | {"cancel_requested": True}
    if execution is not None and execution.status == "pending":
        execution = None  # an unconfirmed order: reconciliation decides, nothing to close yet
    r: float | None = None
    if s.risk_amount is not None:
        try:
            r = close_manually(s, quote, now)
        except CloseError as exc:
            # The paper twin may already be over while the real position still runs.
            if execution is None:
                raise AppError(exc.code, str(exc), 409) from exc
    elif execution is None:
        raise AppError("NOT_FOUND", "Trade not found", 404)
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
        payload={
            "result_r": round(r, 4) if r is not None else None,
            "quote": quote,
            "execution_id": str(execution.id) if execution is not None else None,
        },
    )
    await session.commit()
    await session.refresh(s)
    await publish(redis, "signals", "signal.updated", signal_to_dict(s))
    if execution is not None:  # the P/L is the broker's: it arrives when the worker closes it
        await session.refresh(execution)
        return broker_trade_to_dict(execution, s) | {"close_requested": True}
    trade = trade_to_dict(s)
    await publish(redis, "trades", "trade.closed", trade)
    return trade


@router.get("/performance")
async def get_performance(
    session: Session,
    redis: RedisDep,
    _: AdminUser,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
) -> dict[str, Any]:
    mode, broker = await account_mode(redis)
    outside: float | None = None
    unknown: list[datetime] = []
    if mode != "paper":
        everything, base, outside, unknown = await _broker_closed(session, broker)
    else:
        everything, base = await _paper_closed(session)
    lo, hi = (as_utc(from_) if from_ else None), (as_utc(to) if to else None)

    def inside(at: datetime) -> bool:
        return (lo is None or at >= lo) and (hi is None or at <= hi)

    trades = [t for t in everything if inside(t.closed_at)]
    # A range starts from the balance its earlier trades left, not the account's first one.
    balance = round(base + sum(t.pnl for t in everything if lo and t.closed_at < lo), 2)
    start = lo or (trades[0].closed_at if trades else datetime.now(UTC))
    strategies = by_strategy(trades)
    return {
        "mode": mode,
        "account": broker.get("account") if mode != "paper" else None,
        "initial_balance": balance,
        # Closed trades the broker has not given a P/L for yet: left out of every number.
        "unknown_pnl": sum(1 for at in unknown if inside(at)),
        # Account P/L from trades the platform did not open (by hand, another robot), all time;
        # known only when the funded account's starting balance is configured.
        "outside_pnl": outside,
        "summary": summary(trades, balance),
        "equity": equity_curve(trades, balance, start),
        "monthly": monthly(trades, balance),
        "by_strategy": list(strategies.values()),
        "comparison": await _comparison(session, strategies),
    }


async def _paper_closed(session: AsyncSession) -> tuple[list[ClosedTrade], float]:
    """Every closed paper trade, and the paper account's starting balance."""
    settings = await load_settings(session)
    stmt = trades_query("closed").where(Signal.outcome_at.is_not(None))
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
    return trades, float(settings.account_balance)


async def _broker_closed(
    session: AsyncSession, broker: dict[str, Any]
) -> tuple[list[ClosedTrade], float, float | None, list[datetime]]:
    """The account's closed executions with the broker's P/L: (trades, starting balance, P/L of
    trades opened outside the platform, close times of trades whose P/L is still unknown).

    With a funded account's starting balance configured, the curve starts there and whatever
    the platform's trades do not explain is reported as outside P/L. Otherwise it starts at
    today's balance less the platform's results, so it ends at the real balance."""
    pairs = (
        await session.execute(
            broker_trades_query(str(broker.get("account")), "closed").order_by(Execution.closed_at)
        )
    ).all()
    everything = [broker_trade_to_dict(e, s) for e, s in pairs if e.closed_at is not None]
    # A missing P/L is not a zero: counted as one it turns a win or a loss into a flat trade.
    unknown = [datetime.fromisoformat(t["closed_at"]) for t in everything if t["pnl"] is None]
    trades = [
        ClosedTrade(
            closed_at=datetime.fromisoformat(t["closed_at"]),
            pnl=t["pnl"],
            r=t["result_r"] or 0.0,
            strategy=t["strategy"],
            direction=t["direction"],
        )
        for t in everything
        if t["pnl"] is not None
    ]
    net = sum(t.pnl for t in trades)
    initial = float((await load_profile(session)).prop.initial_balance)
    if initial > 0:
        return trades, initial, round(float(broker["balance"]) - initial - net, 2), unknown
    return trades, float(broker["balance"]) - net, None, unknown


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
