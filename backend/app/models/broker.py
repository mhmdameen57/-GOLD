"""The broker account the platform trades on, set from the admin page (one row, id 1).

While the row does not exist the MetaTrader 5 settings of .env apply (MT5_LOGIN, MT5_SERVER,
MT5_SYMBOL, MT5_PASSWORD, MT5_TRADING_PASSWORD, MT5_SERVER_UTC_OFFSET and the PROP_* rules).
Once saved, the row replaces all of them together: a password stored for one account is never
used for another. The passwords are encrypted with a key derived from SECRET_KEY
(app.core.security.encrypt_text) and never leave the server again: the API only says whether
each one is set. An empty password means "use the one saved in the terminal" (attach mode).

What stays in .env on purpose: EXECUTION_ALLOW_LIVE (real-money accounts) and the bridge.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

MONEY = Numeric(18, 2)


class BrokerSettings(Base):
    __tablename__ = "broker_settings"
    __table_args__ = (CheckConstraint("id = 1", name="broker_settings_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # always 1
    login: Mapped[int] = mapped_column(BigInteger, nullable=False)
    server: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False, server_default="XAUUSD")
    # The broker's clock when it is fixed all year (hours from UTC); None = the NY+7 convention.
    server_utc_offset: Mapped[float | None] = mapped_column(Float)
    password_enc: Mapped[bytes | None] = mapped_column(LargeBinary)  # prices (investor or master)
    trading_password_enc: Mapped[bytes | None] = mapped_column(LargeBinary)  # orders (master)
    # Funded-account rules (app.risk.prop), amounts in account currency; 0 = off.
    prop_initial_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    prop_max_daily_loss: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    prop_max_total_loss: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    prop_buffer_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, server_default="20"
    )
    prop_profit_target: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    prop_min_trading_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    prop_consistency_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, server_default="0"
    )
    prop_consistency_min_day_profit: Mapped[Decimal] = mapped_column(
        MONEY, nullable=False, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    updated_by: Mapped[str | None] = mapped_column(Text)
