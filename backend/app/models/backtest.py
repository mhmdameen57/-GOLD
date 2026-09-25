import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')", name="status"),
        CheckConstraint("mode IN ('single','walk_forward')", name="mode"),
        Index("ix_backtest_runs_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="single")
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False, server_default="XAUUSD")
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    params: Mapped[dict[str, Any]]
    grid: Mapped[dict[str, Any] | None]
    costs: Mapped[dict[str, Any]]
    config: Mapped[dict[str, Any]]
    metrics: Mapped[dict[str, Any] | None]
    stats: Mapped[dict[str, Any] | None]
    equity: Mapped[dict[str, Any] | None]  # {"t": [...unix s], "v": [...]}, ≤ 1000 points
    trades: Mapped[dict[str, Any] | None]  # {"items": [...]}
    windows: Mapped[dict[str, Any] | None]  # walk-forward: {"items": [...]}
    error: Mapped[str | None] = mapped_column(Text)
