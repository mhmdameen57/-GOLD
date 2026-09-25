"""Broker executions (P5). One row per executed signal: the UNIQUE signal_id is the idempotency
key, so a double click, a retried Telegram callback or a restarted worker can never open a
second position for the same signal (FR-EXE, P5-T04)."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, Numeric, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

EXECUTION_STATUSES = ("pending", "open", "partial", "closed", "failed")


class Execution(Base):
    __tablename__ = "executions"
    __table_args__ = (
        CheckConstraint("status IN ('pending','open','partial','closed','failed')", name="status"),
        CheckConstraint("side IN ('BUY','SELL')", name="side"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    signal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("signals.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    actor: Mapped[str] = mapped_column(Text, nullable=False)  # user:… | telegram:… | auto
    broker: Mapped[str] = mapped_column(Text, nullable=False)
    account: Mapped[str | None] = mapped_column(Text)  # login@server
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    stage: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")  # 1 = TP1 done
    lots: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    remaining_lots: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    risk_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    requested_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    fill_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    stop_loss: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    take_profit: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    tp1: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    ticket: Mapped[str | None] = mapped_column(Text, index=True)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)
    pnl: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    error_code: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None]  # broker request/response, retcodes
