"""Agents committee verdicts on approved signals, with the counterfactual outcome

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_reviews",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("signal_id", sa.Uuid(), nullable=True),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("strategy", sa.Text(), nullable=False),
        sa.Column("timeframe", sa.Text(), nullable=False),
        sa.Column("candle_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("setup", postgresql.JSONB(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("stages", postgresql.JSONB(), nullable=False),
        sa.Column("elapsed_ms", sa.Float(), nullable=True),
        sa.Column("outcome", sa.Text(), server_default="pending", nullable=False),
        sa.Column("outcome_state", postgresql.JSONB(), nullable=True),
        sa.Column("result_r", sa.Float(), nullable=True),
        sa.Column("outcome_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_reviews"),
    )
    op.create_index("ix_agent_reviews_candle_time", "agent_reviews", ["candle_time"])
    op.create_index("ix_agent_reviews_outcome", "agent_reviews", ["outcome"])
    op.create_index("ix_agent_reviews_signal_id", "agent_reviews", ["signal_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_reviews_signal_id", table_name="agent_reviews")
    op.drop_index("ix_agent_reviews_outcome", table_name="agent_reviews")
    op.drop_index("ix_agent_reviews_candle_time", table_name="agent_reviews")
    op.drop_table("agent_reviews")
