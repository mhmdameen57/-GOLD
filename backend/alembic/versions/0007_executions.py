"""executions (P5) and the engine-wide execution mode

Revision ID: 0007
Revises: 0006
Create Date: 2026-09-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "executions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("signal_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("broker", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=True),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("stage", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lots", sa.Numeric(8, 2), nullable=False),
        sa.Column("remaining_lots", sa.Numeric(8, 2), nullable=True),
        sa.Column("risk_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("requested_price", sa.Numeric(12, 3), nullable=True),
        sa.Column("fill_price", sa.Numeric(12, 3), nullable=True),
        sa.Column("stop_loss", sa.Numeric(12, 3), nullable=False),
        sa.Column("take_profit", sa.Numeric(12, 3), nullable=True),
        sa.Column("tp1", sa.Numeric(12, 3), nullable=True),
        sa.Column("ticket", sa.Text(), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        sa.Column("pnl", sa.Numeric(18, 2), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("details", postgresql.JSONB(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending','open','partial','closed','failed')",
            name=op.f("ck_executions_status"),
        ),
        sa.CheckConstraint("side IN ('BUY','SELL')", name=op.f("ck_executions_side")),
        sa.ForeignKeyConstraint(
            ["signal_id"], ["signals.id"], name="fk_executions_signal_id_signals", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_executions"),
        sa.UniqueConstraint("signal_id", name="uq_executions_signal_id"),
    )
    op.create_index("ix_executions_ticket", "executions", ["ticket"])
    op.add_column(
        "engine_settings",
        sa.Column("execution_mode", sa.Text(), server_default="signals_only", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_engine_settings_execution_mode"),
        "engine_settings",
        "execution_mode IN ('signals_only','semi_auto','auto')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_engine_settings_execution_mode"), "engine_settings", type_="check")
    op.drop_column("engine_settings", "execution_mode")
    op.drop_index("ix_executions_ticket", table_name="executions")
    op.drop_table("executions")
