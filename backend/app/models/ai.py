"""AI usage and cost log, and the daily market report (P6)."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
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

from app.models.base import Base


class AiUsage(Base):
    """One row per model call (successful or not): tokens and cost, for the monthly budget."""

    __tablename__ = "ai_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    feature: Mapped[str] = mapped_column(Text, nullable=False)  # sentiment | explain | report
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, server_default="0")
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)


class AiReview(Base):
    """Every proposal an AI-reviewed strategy made and what the model decided (app.ai.trader).

    `outcome` / `result_r` are the counterfactual of the RULE proposal (its own entry, stop and
    targets), followed like a paper signal for every row whatever the decision. Comparing the
    rows the model entered with the rows it skipped therefore measures its selection alone;
    the levels it actually traded are on the signal (same timeframe and candle_time)."""

    __tablename__ = "ai_reviews"
    __table_args__ = (
        Index("ix_ai_reviews_candle_time", "candle_time"),
        Index("ix_ai_reviews_outcome", "outcome"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    timeframe: Mapped[str] = mapped_column(Text, nullable=False)
    candle_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    setup: Mapped[dict[str, Any]]  # {entry, stop_loss, take_profits, reasons}: the rule proposal
    decision: Mapped[str] = mapped_column(Text, nullable=False)  # enter | skip | unavailable
    detail: Mapped[str | None] = mapped_column(Text)  # why (low confidence, stop too tight, …)
    confidence: Mapped[float | None] = mapped_column(Float)
    model: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[dict[str, Any] | None]  # the model's raw JSON
    reviewed: Mapped[dict[str, Any] | None]  # {stop_loss, take_profits} after the guardrails
    outcome: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    outcome_state: Mapped[dict[str, Any] | None]
    result_r: Mapped[float | None] = mapped_column(Float)
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiTradeCheck(Base):
    """One re-check of an open trade by the model (app.ai.trade_manager): hold or close, and
    whether a close was sent. Comparing closes with where the price went afterwards measures
    whether the manager helps."""

    __tablename__ = "ai_trade_checks"
    __table_args__ = (Index("ix_ai_trade_checks_execution_id", "execution_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    execution_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    signal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    candle_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)  # the bar close judged
    unrealized_r: Mapped[float] = mapped_column(Float, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)  # hold | close | unavailable
    detail: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    model: Mapped[str | None] = mapped_column(Text)
    facts: Mapped[dict[str, Any] | None]
    answer: Mapped[dict[str, Any] | None]
    acted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class SetupOutcome(Base):
    """The setup memory (app.ai.memory): one row per setup of an AI strategy with its keys and
    how it ended. Sources: "backtest" (the rule setups of the historical backtest, seeded),
    "review" (every live proposal the model reviewed, its rule counterfactual) and "trade" (live
    executions, realized). The entry review is shown the stats of similar rows."""

    __tablename__ = "setup_outcomes"
    __table_args__ = (
        UniqueConstraint("source", "ref", name="uq_setup_outcomes_source_ref"),
        Index("ix_setup_outcomes_lookup", "strategy", "source", "setup", "direction"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)  # backtest | review | trade
    ref: Mapped[str] = mapped_column(Text, nullable=False)  # bar time / review id / execution id
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # bar close
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    setup: Mapped[str] = mapped_column(Text, nullable=False)  # support_touch | … | ltf_sweep
    h1_trend: Mapped[str] = mapped_column(Text, nullable=False)  # up | down | sideways
    session: Mapped[str] = mapped_column(Text, nullable=False)  # asia | london | new_york
    room_bucket: Mapped[str] = mapped_column(Text, nullable=False)
    room: Mapped[float | None] = mapped_column(Float)
    decision: Mapped[str | None] = mapped_column(Text)  # the model's, for "review" rows
    result_r: Mapped[float] = mapped_column(Float, nullable=False)
    exit: Mapped[str | None] = mapped_column(Text)  # sl | be | tp1 | tp2 | timeout | ai_exit …


class AgentReview(Base):
    """One agents-committee verdict on an approved signal (app.ai.agents).

    `stages` holds each agent's answer: {stage: {model, ok, ms, answer | error}}. `setup` is the
    signal's own levels, followed afterwards like a paper signal whatever the verdict (the
    counterfactual, as in `ai_reviews`), so the judge's enter vs skip can be compared on the
    same trades in shadow mode and in gate mode alike."""

    __tablename__ = "agent_reviews"
    __table_args__ = (
        Index("ix_agent_reviews_candle_time", "candle_time"),
        Index("ix_agent_reviews_outcome", "outcome"),
        Index("ix_agent_reviews_signal_id", "signal_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    signal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    timeframe: Mapped[str] = mapped_column(Text, nullable=False)
    candle_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)  # shadow | gate
    setup: Mapped[dict[str, Any]]  # {entry, stop_loss, take_profits}
    decision: Mapped[str] = mapped_column(Text, nullable=False)  # enter | skip | unavailable
    confidence: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[str | None] = mapped_column(Text)  # the judge's Arabic summary
    stages: Mapped[dict[str, Any]]
    elapsed_ms: Mapped[float | None] = mapped_column(Float)
    outcome: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    outcome_state: Mapped[dict[str, Any] | None]
    result_r: Mapped[float | None] = mapped_column(Float)
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DailyReport(Base):
    __tablename__ = "daily_reports"

    day: Mapped[date] = mapped_column(Date, primary_key=True)  # local date in report_timezone
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)  # Arabic plain text
    source: Mapped[str] = mapped_column(Text, nullable=False)  # "ai" | "template"
    data: Mapped[dict[str, Any]]  # the facts the text was written from
