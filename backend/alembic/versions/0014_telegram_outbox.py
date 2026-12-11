"""Telegram outbox: every message is stored before it is sent, and resent if it was not (M1-T11)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "telegram_outbox",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("markup", postgresql.JSONB(), nullable=True),
        sa.Column("signal_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'dropped')", name=op.f("ck_telegram_outbox_status")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_telegram_outbox"),
    )
    op.create_index("ix_telegram_outbox_pending", "telegram_outbox", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_telegram_outbox_pending", table_name="telegram_outbox")
    op.drop_table("telegram_outbox")
