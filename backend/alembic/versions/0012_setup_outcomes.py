"""Setup memory: every AI-strategy setup with its keys and result (app.ai.memory)

Revision ID: 0012
Revises: 0011
Create Date: 2026-10-07
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "setup_outcomes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("strategy", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=False),
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("setup", sa.Text(), nullable=False),
        sa.Column("h1_trend", sa.Text(), nullable=False),
        sa.Column("session", sa.Text(), nullable=False),
        sa.Column("room_bucket", sa.Text(), nullable=False),
        sa.Column("room", sa.Float(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("result_r", sa.Float(), nullable=False),
        sa.Column("exit", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_setup_outcomes"),
        sa.UniqueConstraint("source", "ref", name="uq_setup_outcomes_source_ref"),
    )
    op.create_index(
        "ix_setup_outcomes_lookup",
        "setup_outcomes",
        ["strategy", "source", "setup", "direction"],
    )


def downgrade() -> None:
    op.drop_index("ix_setup_outcomes_lookup", table_name="setup_outcomes")
    op.drop_table("setup_outcomes")
