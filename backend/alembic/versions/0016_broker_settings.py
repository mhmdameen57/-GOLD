"""The broker account and funded-account rules, set from the admin page

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(18, 2)


def upgrade() -> None:
    op.create_table(
        "broker_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("login", sa.BigInteger(), nullable=False),
        sa.Column("server", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), server_default="XAUUSD", nullable=False),
        sa.Column("server_utc_offset", sa.Float(), nullable=True),
        sa.Column("password_enc", sa.LargeBinary(), nullable=True),
        sa.Column("trading_password_enc", sa.LargeBinary(), nullable=True),
        sa.Column("prop_initial_balance", MONEY, server_default="0", nullable=False),
        sa.Column("prop_max_daily_loss", MONEY, server_default="0", nullable=False),
        sa.Column("prop_max_total_loss", MONEY, server_default="0", nullable=False),
        sa.Column("prop_buffer_percent", sa.Numeric(5, 2), server_default="20", nullable=False),
        sa.Column("prop_profit_target", MONEY, server_default="0", nullable=False),
        sa.Column("prop_min_trading_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("prop_consistency_percent", sa.Numeric(5, 2), server_default="0", nullable=False),
        sa.Column("prop_consistency_min_day_profit", MONEY, server_default="0", nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="broker_settings_single_row"),
    )


def downgrade() -> None:
    op.drop_table("broker_settings")
