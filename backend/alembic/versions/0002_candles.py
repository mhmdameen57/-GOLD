"""candles hypertable

Revision ID: 0002
Revises: 0001
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "candles",
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("timeframe", sa.Text(), nullable=False),
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", sa.Float(), nullable=False),
        sa.Column("high", sa.Float(), nullable=False),
        sa.Column("low", sa.Float(), nullable=False),
        sa.Column("close", sa.Float(), nullable=False),
        sa.Column("volume", sa.Float(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "timeframe IN ('M1','M5','M15','H1','H4','D1','W1')",
            name=op.f("ck_candles_timeframe"),
        ),
        sa.CheckConstraint(
            "high >= open AND high >= close AND low <= open AND low <= close AND low > 0",
            name=op.f("ck_candles_ohlc"),
        ),
        sa.PrimaryKeyConstraint("symbol", "timeframe", "time", name="pk_candles"),
    )
    op.execute(
        "SELECT create_hypertable('candles', 'time', chunk_time_interval => INTERVAL '30 days')"
    )
    op.execute(
        "ALTER TABLE candles SET (timescaledb.compress, "
        "timescaledb.compress_segmentby = 'symbol,timeframe', "
        "timescaledb.compress_orderby = 'time DESC')"
    )
    op.execute("SELECT add_compression_policy('candles', INTERVAL '90 days')")


def downgrade() -> None:
    op.execute("SELECT remove_compression_policy('candles', if_exists => true)")
    op.drop_table("candles")
