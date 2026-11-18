"""Funded (prop-firm) account rules: a maximum daily loss and a maximum total loss, in money.

The firm judges the account on the broker's own numbers, so this guard does too — balance,
equity, every closed deal and every open position on the account, manual ones included — not
on the platform's records. It stops `buffer_percent` short of each limit (slippage, gaps,
commission), and judges a new trade on the worst case: every open position and the new one
all hitting their stops.

    daily loss  = balance at the start of the broker day − equity
    total loss  = initial balance − equity                      (static, from the start)

Consistency (withdrawals only): once today's profit, open trades included, reaches the most one
day may earn for the score to stay within the firm's %, no new trade opens until the next day.
Open trades keep their exits.

Profit target (evaluation phases): once the equity is the target above the initial balance, every
position is closed to lock it in and no new trade opens — except, while trading days are still
missing, one minimum-lot trade a day so the day counts.

Enforced by the execution worker: a new order is refused when its worst case would cross a
cap (app.execution.service); a cap reached by the equity closes every position on the account,
and the total cap also turns the kill switch on (app.execution.monitor).
"""

from dataclasses import dataclass
from decimal import Decimal

PROP_DAILY_LIMIT = "PROP_DAILY_LIMIT"
PROP_TOTAL_LIMIT = "PROP_TOTAL_LIMIT"
PROP_NO_STOP = "PROP_NO_STOP"  # an open position without a stop: the worst case is unbounded
PROP_CONSISTENCY = "PROP_CONSISTENCY"  # today's profit is already as large as the score allows
PROP_TARGET_REACHED = "PROP_TARGET_REACHED"  # phase passed: nothing left to win, only to lose


@dataclass(frozen=True)
class PropRules:
    initial_balance: Decimal
    max_daily_loss: Decimal  # the firm's limits, positive amounts in account currency; 0 = off
    max_total_loss: Decimal
    buffer_percent: Decimal = Decimal(20)
    # Consistency score (best day ÷ net profit, withdrawals need it <= this %); 0 = off. A day
    # stops opening trades once its profit alone would push the score past it — at least
    # `consistency_min_day_profit`, so the first days (no profit to compare with) can trade.
    consistency_percent: Decimal = Decimal(0)
    consistency_min_day_profit: Decimal = Decimal(0)
    profit_target: Decimal = Decimal(0)  # 0 = none (funded stage)
    min_trading_days: int = 0

    @property
    def enabled(self) -> bool:
        return self.max_daily_loss > 0 or self.max_total_loss > 0

    def _cap(self, limit: Decimal) -> Decimal:
        return (limit * (1 - self.buffer_percent / 100)).quantize(Decimal("0.01"))

    @property
    def daily_cap(self) -> Decimal:
        return self._cap(self.max_daily_loss)

    @property
    def total_cap(self) -> Decimal:
        return self._cap(self.max_total_loss) if self.initial_balance > 0 else Decimal(0)


@dataclass(frozen=True)
class PropState:
    balance: Decimal
    equity: Decimal
    closed_today: Decimal  # net P/L of the deals closed since the broker day started
    open_risk: Decimal | None  # lost if every open position hits its stop; None = one has none
    trading_days: int = 0  # broker days on which a trade was opened
    traded_today: bool = False

    @property
    def day_start_balance(self) -> Decimal:
        return self.balance - self.closed_today


def losses(rules: PropRules, state: PropState, extra: Decimal = Decimal(0)) -> dict[str, Decimal]:
    """Daily and total loss at `equity − extra` (positive = loss)."""
    equity = state.equity - extra
    return {
        "daily": state.day_start_balance - equity,
        "total": rules.initial_balance - equity if rules.initial_balance > 0 else Decimal(0),
    }


def breach(rules: PropRules, state: PropState) -> str | None:
    """A cap the equity has reached now: every position must be closed."""
    loss = losses(rules, state)
    if rules.total_cap > 0 and loss["total"] >= rules.total_cap:
        return PROP_TOTAL_LIMIT
    if rules.daily_cap > 0 and loss["daily"] >= rules.daily_cap:
        return PROP_DAILY_LIMIT
    return None


def day_profit_cap(rules: PropRules, state: PropState) -> Decimal | None:
    """The most today may earn: P / (before + P) <= c  ⇔  P <= c / (1 − c) × before, where
    `before` is the net profit up to today's start. None when the rule is off."""
    c = rules.consistency_percent / 100
    if not 0 < c < 1 or rules.initial_balance <= 0:
        return None
    before = state.day_start_balance - rules.initial_balance
    return max(rules.consistency_min_day_profit, (c / (1 - c) * before).quantize(Decimal("0.01")))


def target_reached(rules: PropRules, state: PropState) -> bool:
    return (
        rules.profit_target > 0
        and rules.initial_balance > 0
        and state.equity - rules.initial_balance >= rules.profit_target
    )


def needs_trading_day(rules: PropRules, state: PropState) -> bool:
    """Target reached but a trading day is still missing: a minimum-lot trade may open today."""
    return (
        target_reached(rules, state)
        and state.trading_days < rules.min_trading_days
        and not state.traded_today
    )


def report(rules: PropRules, state: PropState) -> dict[str, float | int | None]:
    """What the dashboard shows: each limit, where the worker stops, how much is used."""
    loss = losses(rules, state)
    cap = day_profit_cap(rules, state)

    def money(v: Decimal) -> float:
        return float(round(v, 2))

    return {
        "initial_balance": money(rules.initial_balance),
        "equity": money(state.equity),
        "daily_loss": money(max(Decimal(0), loss["daily"])),
        "daily_limit": money(rules.max_daily_loss),
        "daily_cap": money(rules.daily_cap),
        "total_loss": money(max(Decimal(0), loss["total"])),
        "total_limit": money(rules.max_total_loss),
        "total_cap": money(rules.total_cap),
        "profit": money(state.equity - rules.initial_balance),
        "profit_target": money(rules.profit_target) or None,
        "trading_days": state.trading_days,
        "min_trading_days": rules.min_trading_days or None,
        "day_profit": money(state.equity - state.day_start_balance),
        "day_profit_cap": money(cap) if cap is not None else None,
    }


def check_new_trade(rules: PropRules, state: PropState, new_risk: Decimal) -> str | None:
    """None when the worst case — every open stop and the new one hit — stays within the caps
    and today's profit has room left under the consistency cap."""
    if not rules.enabled:
        return None
    if reached := breach(rules, state):
        return reached
    if state.open_risk is None:
        return PROP_NO_STOP
    loss = losses(rules, state, state.open_risk + new_risk)
    if rules.total_cap > 0 and loss["total"] > rules.total_cap:
        return PROP_TOTAL_LIMIT
    if rules.daily_cap > 0 and loss["daily"] > rules.daily_cap:
        return PROP_DAILY_LIMIT
    if target_reached(rules, state) and not needs_trading_day(rules, state):
        return PROP_TARGET_REACHED
    cap = day_profit_cap(rules, state)
    if cap is not None and state.equity - state.day_start_balance >= cap:
        return PROP_CONSISTENCY
    return None
