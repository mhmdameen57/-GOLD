"""Profit lock settings: the strategy's own rule, pip levels (1–2, optionally stepping on), or off

Revision ID: 0010
Revises: 0009
Create Date: 2026-10-02
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "engine_settings",
        sa.Column("profit_lock_mode", sa.Text(), server_default="strategy", nullable=False),
    )
    op.add_column(
        "engine_settings",
        sa.Column("profit_lock_trigger_pips", sa.Float(), server_default="200", nullable=False),
    )
    op.add_column(
        "engine_settings",
        sa.Column("profit_lock_pips", sa.Float(), server_default="100", nullable=False),
    )
    op.add_column("engine_settings", sa.Column("profit_lock2_trigger_pips", sa.Float()))
    op.add_column("engine_settings", sa.Column("profit_lock2_pips", sa.Float()))
    op.add_column(
        "engine_settings",
        sa.Column("profit_lock_trail", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_engine_settings_profit_lock_mode"),
        "engine_settings",
        "profit_lock_mode IN ('strategy','pips','off')",
    )
    op.create_check_constraint(
        op.f("ck_engine_settings_profit_lock_pips"),
        "engine_settings",
        "profit_lock_pips >= 0 AND profit_lock_pips < profit_lock_trigger_pips",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_engine_settings_profit_lock_pips"), "engine_settings", type_="check"
    )
    op.drop_constraint(
        op.f("ck_engine_settings_profit_lock_mode"), "engine_settings", type_="check"
    )
    op.drop_column("engine_settings", "profit_lock_trail")
    op.drop_column("engine_settings", "profit_lock2_pips")
    op.drop_column("engine_settings", "profit_lock2_trigger_pips")
    op.drop_column("engine_settings", "profit_lock_pips")
    op.drop_column("engine_settings", "profit_lock_trigger_pips")
    op.drop_column("engine_settings", "profit_lock_mode")
