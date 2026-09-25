"""auth (refresh tokens, 2FA columns), trading hours, manual paper close

Revision ID: 0006
Revises: 0005
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_OUTCOMES = "'pending','sl','be','tp1','tp2','timeout','none'"
NEW_OUTCOMES = OLD_OUTCOMES + ",'manual'"


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "two_factor_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column("users", sa.Column("backup_codes", postgresql.JSONB(), nullable=True))
    op.add_column("users", sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_refresh_tokens_user_id_users", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_tokens"),
        sa.UniqueConstraint("token_hash", name="uq_refresh_tokens_token_hash"),
    )
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])

    op.add_column(
        "engine_settings",
        sa.Column(
            "allowed_sessions", sa.Text(), server_default="asia,london,new_york", nullable=False
        ),
    )

    op.drop_constraint(op.f("ck_signals_outcome"), "signals", type_="check")
    op.create_check_constraint(
        op.f("ck_signals_outcome"), "signals", f"outcome IN ({NEW_OUTCOMES})"
    )


def downgrade() -> None:
    op.execute("UPDATE signals SET outcome = 'timeout' WHERE outcome = 'manual'")
    op.drop_constraint(op.f("ck_signals_outcome"), "signals", type_="check")
    op.create_check_constraint(
        op.f("ck_signals_outcome"), "signals", f"outcome IN ({OLD_OUTCOMES})"
    )
    op.drop_column("engine_settings", "allowed_sessions")
    op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_user_id", table_name="refresh_tokens")
    op.drop_table("refresh_tokens")
    op.drop_column("users", "last_login_at")
    op.drop_column("users", "backup_codes")
    op.drop_column("users", "two_factor_enabled")
