"""Telegram links belong to an admin account (T0-1)

A linked chat can execute signals and switch the kill switch. Until now a link recorded no
account, so it outlived the admin who made it (disabled, demoted, or anyone who once had a
session). Each link now carries the admin's user id and the Telegram account that linked it.
Links made before this revision have neither: they are deactivated, and the admin links the
chat again from Settings (a new token, /start <token> in a private chat with the bot).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("telegram_links", sa.Column("user_id", sa.Uuid(), nullable=True))
    op.add_column("telegram_links", sa.Column("telegram_user_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "fk_telegram_links_user_id_users",
        "telegram_links",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_telegram_links_user_id", "telegram_links", ["user_id"])
    op.execute("UPDATE telegram_links SET active = false WHERE user_id IS NULL")


def downgrade() -> None:
    op.drop_index("ix_telegram_links_user_id", table_name="telegram_links")
    op.drop_constraint("fk_telegram_links_user_id_users", "telegram_links", type_="foreignkey")
    op.drop_column("telegram_links", "telegram_user_id")
    op.drop_column("telegram_links", "user_id")
