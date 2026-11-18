"""Pre-trade risk checks (FR-RSK-01…07, P3-T07). Pure functions; Decimal money.

Order of checks — the first failure is the reject reason recorded in the audit log:
    KILL_SWITCH → RISK_WEEKLY_LIMIT → RISK_DAILY_LIMIT → RISK_MAX_OPEN → RISK_MIN_RR → sizing

Daily/weekly losses include floating P/L of open positions (FR-RSK-04/05) and are measured
against the balance at the start of the trading day/week. Days and weeks roll over at
17:00 New York (the "server time" convention, see app.data.market_hours).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.data.market_hours import NEW_YORK, SERVER_OFFSET, server_wall_to_utc, week_start_utc
from app.risk.sizing import MAX_RISK_PERCENT, XAUUSD, SymbolSpec, position_size, risk_amount


@dataclass(frozen=True)
class RiskSettings:
    risk_percent: Decimal
    daily_loss_limit_percent: Decimal
    weekly_loss_limit_percent: Decimal
    max_open_trades: int
    min_risk_reward: Decimal

    def __post_init__(self) -> None:
        if not Decimal(0) < self.risk_percent <= MAX_RISK_PERCENT:
            raise ValueError(f"risk_percent must be in (0, {MAX_RISK_PERCENT}]")


@dataclass(frozen=True)
class AccountSnapshot:
    balance: Decimal  # closed-trade balance now
    realized_today: Decimal  # closed P/L since the trading day started
    realized_week: Decimal  # closed P/L since the trading week started
    floating: Decimal  # unrealised P/L of open positions
    open_positions: int


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str | None
    lots: Decimal
    risk_amount: Decimal


def trading_day_start(now: datetime) -> datetime:
    """Start of the trading day containing `now`: 00:00 server time (= 17:00 New York)."""
    server = now.astimezone(NEW_YORK).replace(tzinfo=None) + SERVER_OFFSET
    midnight = server.replace(hour=0, minute=0, second=0, microsecond=0)
    return server_wall_to_utc(midnight)


def trading_week_start(now: datetime) -> datetime:
    return week_start_utc(now)


def _loss_hit(
    realized: Decimal, floating: Decimal, balance_at_start: Decimal, limit: Decimal
) -> bool:
    loss = -(realized + floating)
    return balance_at_start > 0 and loss >= balance_at_start * limit / Decimal(100)


def check_signal(
    account: AccountSnapshot,
    settings: RiskSettings,
    *,
    entry: Decimal,
    stop: Decimal,
    risk_reward: Decimal,
    kill_switch: bool,
    spec: SymbolSpec = XAUUSD,
) -> RiskDecision:
    zero = Decimal(0)

    def reject(reason: str) -> RiskDecision:
        return RiskDecision(False, reason, zero, zero)

    if kill_switch:
        return reject("KILL_SWITCH")
    if _loss_hit(
        account.realized_week,
        account.floating,
        account.balance - account.realized_week,
        settings.weekly_loss_limit_percent,
    ):
        return reject("RISK_WEEKLY_LIMIT")
    if _loss_hit(
        account.realized_today,
        account.floating,
        account.balance - account.realized_today,
        settings.daily_loss_limit_percent,
    ):
        return reject("RISK_DAILY_LIMIT")
    if account.open_positions >= settings.max_open_trades:
        return reject("RISK_MAX_OPEN")
    if risk_reward < settings.min_risk_reward:
        return reject("RISK_MIN_RR")

    # Size on equity (balance + floating) so open losses shrink new positions.
    equity = account.balance + account.floating
    if equity <= 0:
        return reject("RISK_NO_EQUITY")
    lots = position_size(equity, settings.risk_percent, entry, stop, spec)
    if lots == zero:
        return reject("RISK_BELOW_MIN_LOT")
    return RiskDecision(True, None, lots, risk_amount(lots, entry, stop, spec))


def explain(
    reason: str | None,
    account: AccountSnapshot,
    settings: RiskSettings,
    *,
    now: datetime,
    entry: Decimal,
    stop: Decimal,
    risk_reward: Decimal,
    spec: SymbolSpec = XAUUSD,
) -> str:
    """The numbers behind a check_signal refusal, for the person who has to act on it."""
    equity = account.balance + account.floating
    if reason in ("RISK_WEEKLY_LIMIT", "RISK_DAILY_LIMIT"):
        daily = reason == "RISK_DAILY_LIMIT"
        realized = account.realized_today if daily else account.realized_week
        start = account.balance - realized
        pct = settings.daily_loss_limit_percent if daily else settings.weekly_loss_limit_percent
        loss = -(realized + account.floating)
        return (
            f"{'daily' if daily else 'weekly'} loss {loss:.2f} (closed + floating) reached the "
            f"{pct}% limit of {start * pct / 100:.2f}; it lifts at "
            f"{next_reset(now, daily).isoformat()}"
        )
    if reason == "RISK_MAX_OPEN":
        return (
            f"{account.open_positions} trades or pending orders are open, the maximum is "
            f"{settings.max_open_trades}"
        )
    if reason == "RISK_MIN_RR":
        distance = abs(entry - stop) * settings.min_risk_reward
        return (
            f"reward/risk {risk_reward} is below the minimum {settings.min_risk_reward}: with this "
            f"stop the target (or the average of two) must be at least {distance:.2f} from "
            f"{entry}"
        )
    if reason == "RISK_NO_EQUITY":
        return f"equity {equity:.2f} leaves nothing to risk"
    if reason == "RISK_BELOW_MIN_LOT":
        budget = equity * settings.risk_percent / 100
        return (
            f"{settings.risk_percent}% of {equity:.2f} is {budget:.2f}, less than the minimum lot "
            f"{spec.min_lot} risks over this {abs(entry - stop):.2f} stop "
            f"({risk_amount(spec.min_lot, entry, stop, spec):.2f}): move the stop closer"
        )
    return reason or "risk check"


def next_reset(now: datetime, daily: bool = True) -> datetime:
    """When a daily (or weekly) limit lifts — shown to the user in the rejection message."""
    start = trading_day_start(now) if daily else trading_week_start(now)
    return start + (timedelta(days=1) if daily else timedelta(weeks=1))
