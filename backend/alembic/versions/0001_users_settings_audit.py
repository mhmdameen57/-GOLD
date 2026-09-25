"""users, user_settings, audit_log + extensions

Revision ID: 0001
Revises:
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), server_default="user", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("totp_secret_enc", sa.LargeBinary(), nullable=True),
        sa.Column(
            "disclaimer_accepted", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        *_timestamps(),
        sa.CheckConstraint("role IN ('user', 'admin')", name=op.f("ck_users_role")),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_users_email_lowercase")),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    op.create_table(
        "user_settings",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("risk_percent", sa.Numeric(4, 2), server_default="1.00", nullable=False),
        sa.Column(
            "daily_loss_limit_percent", sa.Numeric(4, 2), server_default="3.00", nullable=False
        ),
        sa.Column(
            "weekly_loss_limit_percent", sa.Numeric(4, 2), server_default="6.00", nullable=False
        ),
        sa.Column("max_open_trades", sa.Integer(), server_default="2", nullable=False),
        sa.Column("min_risk_reward", sa.Numeric(4, 2), server_default="1.50", nullable=False),
        sa.Column("news_filter_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("execution_mode", sa.Text(), server_default="signals_only", nullable=False),
        sa.Column("language", sa.Text(), server_default="ar", nullable=False),
        sa.Column("theme", sa.Text(), server_default="system", nullable=False),
        sa.Column("timezone", sa.Text(), server_default="UTC", nullable=False),
        *_timestamps(),
        sa.CheckConstraint(
            "risk_percent > 0 AND risk_percent <= 2.00", name=op.f("ck_user_settings_risk_percent")
        ),
        sa.CheckConstraint(
            "daily_loss_limit_percent > 0 AND daily_loss_limit_percent <= 10",
            name=op.f("ck_user_settings_daily_loss_limit"),
        ),
        sa.CheckConstraint(
            "weekly_loss_limit_percent > 0 AND weekly_loss_limit_percent <= 20",
            name=op.f("ck_user_settings_weekly_loss_limit"),
        ),
        sa.CheckConstraint(
            "max_open_trades BETWEEN 1 AND 10", name=op.f("ck_user_settings_max_open_trades")
        ),
        sa.CheckConstraint("min_risk_reward >= 0.5", name=op.f("ck_user_settings_min_risk_reward")),
        sa.CheckConstraint(
            "news_filter_minutes BETWEEN 0 AND 240",
            name=op.f("ck_user_settings_news_filter_minutes"),
        ),
        sa.CheckConstraint(
            "execution_mode IN ('signals_only', 'semi_auto', 'auto')",
            name=op.f("ck_user_settings_execution_mode"),
        ),
        sa.CheckConstraint("language IN ('ar', 'en')", name=op.f("ck_user_settings_language")),
        sa.CheckConstraint(
            "theme IN ('system', 'light', 'dark')", name=op.f("ck_user_settings_theme")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="CASCADE", name="fk_user_settings_user_id_users"
        ),
        sa.PrimaryKeyConstraint("user_id", name="pk_user_settings"),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("entity", sa.Text(), nullable=True),
        sa.Column("entity_id", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
    )
    op.create_index("ix_audit_log_entity", "audit_log", ["entity", "entity_id"])
    op.create_index("ix_audit_log_time", "audit_log", ["time"])


def downgrade() -> None:
    op.drop_index("ix_audit_log_time", table_name="audit_log")
    op.drop_index("ix_audit_log_entity", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_table("user_settings")
    op.drop_table("users")
    # Extensions are left installed: dropping them could affect other schemas.
