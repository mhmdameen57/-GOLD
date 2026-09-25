"""signals, strategy_configs, engine_settings, system_state, telegram_links

Revision ID: 0005
Revises: 0004
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = "'candidate','rejected','active','expired','cancelled','executed','failed','open','partially_closed','closed'"
OUTCOMES = "'pending','sl','be','tp1','tp2','timeout','none'"


def _ts(name: str, nullable: bool = False, default: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.func.now() if default else None,
        nullable=nullable,
    )


def upgrade() -> None:
    jsonb = postgresql.JSONB()

    op.create_table(
        "signals",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        _ts("created_at", default=True),
        sa.Column("symbol", sa.Text(), server_default="XAUUSD", nullable=False),
        sa.Column("timeframe", sa.Text(), nullable=False),
        _ts("candle_time"),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("entry_type", sa.Text(), server_default="MARKET", nullable=False),
        sa.Column("entry", sa.Numeric(12, 3), nullable=False),
        sa.Column("stop_loss", sa.Numeric(12, 3), nullable=False),
        sa.Column("take_profits", jsonb, nullable=False),
        sa.Column("risk_reward", sa.Numeric(6, 2), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=False),
        sa.Column("strategy", sa.Text(), nullable=False),
        sa.Column("votes", jsonb, nullable=False),
        sa.Column("reasons", jsonb, nullable=False),
        sa.Column("macro_score", sa.Float(), nullable=True),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default="candidate", nullable=False),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        _ts("valid_until"),
        sa.Column("lots", sa.Numeric(8, 2), nullable=True),
        sa.Column("risk_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("outcome", sa.Text(), server_default="pending", nullable=False),
        sa.Column("outcome_state", jsonb, nullable=True),
        sa.Column("result_r", sa.Float(), nullable=True),
        _ts("outcome_at", nullable=True),
        _ts("updated_at", default=True),
        sa.CheckConstraint(f"status IN ({STATUSES})", name=op.f("ck_signals_status")),
        sa.CheckConstraint(f"outcome IN ({OUTCOMES})", name=op.f("ck_signals_outcome")),
        sa.CheckConstraint("direction IN ('BUY','SELL')", name=op.f("ck_signals_direction")),
        sa.CheckConstraint(
            "entry_type IN ('MARKET','LIMIT','STOP')", name=op.f("ck_signals_entry_type")
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name=op.f("ck_signals_confidence")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_signals"),
        sa.UniqueConstraint("symbol", "timeframe", "candle_time", name="uq_signals_bar"),
    )
    op.create_index("ix_signals_created_at", "signals", ["created_at"])
    op.create_index("ix_signals_status", "signals", ["status"])

    op.create_table(
        "strategy_configs",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "execution_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("weight", sa.Float(), server_default="1", nullable=False),
        sa.Column("params", jsonb, nullable=False),
        sa.Column("disabled_reason", sa.Text(), nullable=True),
        _ts("created_at", default=True),
        _ts("updated_at", default=True),
        sa.CheckConstraint("weight >= 0 AND weight <= 5", name=op.f("ck_strategy_configs_weight")),
        sa.PrimaryKeyConstraint("name", name="pk_strategy_configs"),
    )

    op.create_table(
        "engine_settings",
        sa.Column("id", sa.Integer(), server_default="1", nullable=False),
        sa.Column("min_confidence", sa.Float(), server_default="0.6", nullable=False),
        sa.Column("news_filter_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("news_countries", sa.Text(), server_default="USD", nullable=False),
        sa.Column("max_spread_multiple", sa.Float(), server_default="2", nullable=False),
        sa.Column("risk_percent", sa.Numeric(4, 2), server_default="0.50", nullable=False),
        sa.Column(
            "daily_loss_limit_percent", sa.Numeric(4, 2), server_default="3.00", nullable=False
        ),
        sa.Column(
            "weekly_loss_limit_percent", sa.Numeric(4, 2), server_default="6.00", nullable=False
        ),
        sa.Column("max_open_trades", sa.Integer(), server_default="2", nullable=False),
        sa.Column("min_risk_reward", sa.Numeric(4, 2), server_default="1.50", nullable=False),
        sa.Column("account_balance", sa.Numeric(18, 2), server_default="10000", nullable=False),
        sa.Column("health_window", sa.Integer(), server_default="40", nullable=False),
        sa.Column("health_min_profit_factor", sa.Float(), server_default="1.0", nullable=False),
        _ts("created_at", default=True),
        _ts("updated_at", default=True),
        sa.CheckConstraint("id = 1", name=op.f("ck_engine_settings_singleton")),
        sa.CheckConstraint(
            "risk_percent > 0 AND risk_percent <= 2.00",
            name=op.f("ck_engine_settings_risk_percent"),
        ),
        sa.CheckConstraint(
            "min_confidence >= 0 AND min_confidence <= 1",
            name=op.f("ck_engine_settings_min_confidence"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_engine_settings"),
    )

    op.create_table(
        "system_state",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", jsonb, nullable=False),
        _ts("updated_at", default=True),
        sa.PrimaryKeyConstraint("key", name="pk_system_state"),
    )

    op.create_table(
        "telegram_links",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.Text(), nullable=True),
        sa.Column("language", sa.Text(), server_default="ar", nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        _ts("linked_at", default=True),
        sa.PrimaryKeyConstraint("chat_id", name="pk_telegram_links"),
    )


def downgrade() -> None:
    op.drop_table("telegram_links")
    op.drop_table("system_state")
    op.drop_table("engine_settings")
    op.drop_table("strategy_configs")
    op.drop_index("ix_signals_status", table_name="signals")
    op.drop_index("ix_signals_created_at", table_name="signals")
    op.drop_table("signals")
