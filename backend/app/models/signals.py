"""Signals, strategy configuration, engine settings and small system state (P3)."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

SIGNAL_STATUSES = (
    "candidate",
    "rejected",
    "active",
    "expired",
    "cancelled",
    "executed",
    "failed",
    "open",
    "partially_closed",
    "closed",
)
OUTCOMES = ("pending", "sl", "be", "tp1", "tp2", "timeout", "none", "manual")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (
        CheckConstraint(_in("status", SIGNAL_STATUSES), name="status"),
        CheckConstraint(_in("outcome", OUTCOMES), name="outcome"),
        CheckConstraint("direction IN ('BUY','SELL')", name="direction"),
        CheckConstraint("entry_type IN ('MARKET','LIMIT','STOP')", name="entry_type"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence"),
        # One decision per closed entry bar: re-processing the same candle cannot duplicate it.
        UniqueConstraint("symbol", "timeframe", "candle_time", name="uq_signals_bar"),
        Index("ix_signals_created_at", "created_at"),
        Index("ix_signals_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False, server_default="XAUUSD")
    timeframe: Mapped[str] = mapped_column(Text, nullable=False)
    candle_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    entry_type: Mapped[str] = mapped_column(Text, nullable=False, server_default="MARKET")
    entry: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    take_profits: Mapped[dict[str, Any]]  # {"values": [tp1, tp2]}
    risk_reward: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)  # primary (highest-weighted) vote
    votes: Mapped[dict[str, Any]]  # {"items": [{strategy, direction, confidence, weight}, …]}
    reasons: Mapped[dict[str, Any]]  # {"items": [{code, params}, …]}
    macro_score: Mapped[float | None] = mapped_column(Float)
    explanation: Mapped[str | None] = mapped_column(Text)  # P6
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="candidate")
    reject_reason: Mapped[str | None] = mapped_column(Text)
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Suggested size for the configured account (execution in P5 recomputes on the live balance).
    lots: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    risk_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    # Virtual outcome tracked from subsequent candles (signals-only mode, strategy health).
    outcome: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    outcome_state: Mapped[dict[str, Any] | None]
    result_r: Mapped[float | None] = mapped_column(Float)
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class StrategyConfig(TimestampMixin, Base):
    """Per-strategy switches (FR-SIG-02). `enabled` = produces signals; `execution_enabled` =
    may be executed automatically (P5); auto-disabled by the health monitor."""

    __tablename__ = "strategy_configs"
    __table_args__ = (CheckConstraint("weight >= 0 AND weight <= 5", name="weight"),)

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    execution_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    weight: Mapped[float] = mapped_column(Float, nullable=False, server_default="1")
    params: Mapped[dict[str, Any]]
    disabled_reason: Mapped[str | None] = mapped_column(Text)
    # Live trading rules changed on the settings page, only what differs from the strategy's
    # code (app.strategies.rules); {} = as written and tested.
    rules: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default=text("'{}'"))


class EngineSettings(TimestampMixin, Base):
    """System-wide signal & risk settings (single row, id = 1) until per-user auth (P4-C)."""

    __tablename__ = "engine_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("risk_percent > 0 AND risk_percent <= 2.00", name="risk_percent"),
        CheckConstraint("min_confidence >= 0 AND min_confidence <= 1", name="min_confidence"),
        CheckConstraint(
            "execution_mode IN ('signals_only','semi_auto','auto')", name="execution_mode"
        ),
        CheckConstraint("profit_lock_mode IN ('strategy','pips','off')", name="profit_lock_mode"),
        CheckConstraint(
            "profit_lock_pips >= 0 AND profit_lock_pips < profit_lock_trigger_pips",
            name="profit_lock_pips",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    min_confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default="0.6")
    news_filter_minutes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="30")
    news_countries: Mapped[str] = mapped_column(Text, nullable=False, server_default="USD")
    max_spread_multiple: Mapped[float] = mapped_column(Float, nullable=False, server_default="2")
    risk_percent: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, server_default="0.50"
    )
    daily_loss_limit_percent: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, server_default="3.00"
    )
    weekly_loss_limit_percent: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, server_default="6.00"
    )
    max_open_trades: Mapped[int] = mapped_column(Integer, nullable=False, server_default="2")
    min_risk_reward: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, server_default="1.50"
    )
    # Paper account until a broker is connected (P5).
    account_balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, server_default="10000"
    )
    # Strategy health (report recommendation): auto-disable execution below this rolling PF.
    health_window: Mapped[int] = mapped_column(Integer, nullable=False, server_default="40")
    health_min_profit_factor: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="1.0"
    )
    # Trading hours (P4-T19): signals are issued only in these sessions (comma-separated).
    # P5: signals_only | semi_auto (a person confirms each order) | auto (eligible strategies).
    execution_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="signals_only")
    allowed_sessions: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="asia,london,new_york"
    )
    # Profit lock (app.risk.profit_lock): "strategy" = each strategy's own rule in R, "pips" =
    # these pips for every strategy, "off". Applies to trades opened after a change.
    profit_lock_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="strategy")
    profit_lock_trigger_pips: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="200"
    )
    profit_lock_pips: Mapped[float] = mapped_column(Float, nullable=False, server_default="100")
    # Optional second level, and stepping on past the last level by its spacing.
    profit_lock2_trigger_pips: Mapped[float | None] = mapped_column(Float)
    profit_lock2_pips: Mapped[float | None] = mapped_column(Float)
    profit_lock_trail: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class SystemState(Base):
    """Durable key/value state that must survive Redis restarts (e.g. the kill switch)."""

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict[str, Any]]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TelegramLink(Base):
    __tablename__ = "telegram_links"

    chat_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True
    )
    username: Mapped[str | None] = mapped_column(Text)
    # The admin who created the link token (T0-1): the chat acts as this account, and stops
    # working when it is disabled or no longer an admin. NULL only on links made before 0013,
    # which that migration deactivated.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # The Telegram account that sent /start: only it may press this chat's buttons.
    telegram_user_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite")
    )
    language: Mapped[str] = mapped_column(Text, nullable=False, server_default="ar")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


OUTBOX_STATUSES = ("pending", "sent", "dropped")


class TelegramOutbox(Base):
    """Every Telegram message, written before it is sent (M1-T11): one that could not be sent
    (bot down, network, Telegram refusing) is sent again when the bot is back, and a signal that
    is no longer active by then goes out as missed, never as a recommendation."""

    __tablename__ = "telegram_outbox"
    __table_args__ = (
        CheckConstraint(_in("status", OUTBOX_STATUSES), name="status"),
        Index("ix_telegram_outbox_pending", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True, autoincrement=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    markup: Mapped[dict[str, Any] | None]
    signal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # judged again before a resend
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
