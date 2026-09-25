import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

# Hard cap from FR-RSK-01: no setting may exceed 2% risk per trade.
MAX_RISK_PERCENT = Decimal("2.00")


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)  # stored lowercase
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False, server_default="user")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    totp_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    # The secret above is stored at setup; 2FA is enforced only after a code confirms it.
    two_factor_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    backup_codes: Mapped[dict[str, Any] | None]  # {"hashes": [sha256, ...]}, each usable once
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disclaimer_accepted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    settings: Mapped["UserSettings"] = relationship(back_populates="user", uselist=False)

    __table_args__ = (
        CheckConstraint("role IN ('user', 'admin')", name="role"),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
    )


class UserSettings(TimestampMixin, Base):
    __tablename__ = "user_settings"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    risk_percent: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, server_default="1.00"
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
    news_filter_minutes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="30")
    execution_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="signals_only")
    language: Mapped[str] = mapped_column(Text, nullable=False, server_default="ar")
    theme: Mapped[str] = mapped_column(Text, nullable=False, server_default="system")
    timezone: Mapped[str] = mapped_column(Text, nullable=False, server_default="UTC")

    user: Mapped[User] = relationship(back_populates="settings")

    __table_args__ = (
        CheckConstraint("risk_percent > 0 AND risk_percent <= 2.00", name="risk_percent"),
        CheckConstraint(
            "daily_loss_limit_percent > 0 AND daily_loss_limit_percent <= 10",
            name="daily_loss_limit",
        ),
        CheckConstraint(
            "weekly_loss_limit_percent > 0 AND weekly_loss_limit_percent <= 20",
            name="weekly_loss_limit",
        ),
        CheckConstraint("max_open_trades BETWEEN 1 AND 10", name="max_open_trades"),
        CheckConstraint("min_risk_reward >= 0.5", name="min_risk_reward"),
        CheckConstraint("news_filter_minutes BETWEEN 0 AND 240", name="news_filter_minutes"),
        CheckConstraint(
            "execution_mode IN ('signals_only', 'semi_auto', 'auto')", name="execution_mode"
        ),
        CheckConstraint("language IN ('ar', 'en')", name="language"),
        CheckConstraint("theme IN ('system', 'light', 'dark')", name="theme"),
    )


class RefreshToken(Base):
    """Opaque refresh tokens (only the SHA-256 is stored). Rotated on every use; presenting a
    token that was already rotated revokes its whole family (stolen-token detection)."""

    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_agent: Mapped[str | None] = mapped_column(Text)
