"""Edge cases of the risk rules that the scenario tests do not reach (the CI gate keeps app/risk
at 100 % coverage)."""

from datetime import UTC, datetime
from decimal import Decimal as D

from app.risk.limits import AccountSnapshot, RiskSettings, explain
from app.risk.profit_lock import ProfitLock, check_levels, tightened
from app.risk.prop import (
    PROP_DAILY_LIMIT,
    PROP_TOTAL_LIMIT,
    PropRules,
    PropState,
    check_new_trade,
)

NOW = datetime(2026, 11, 18, 12, tzinfo=UTC)
LIMITS = RiskSettings(D("0.5"), D("4"), D("8"), 3, D("1.5"))


def test_explain_without_equity_and_for_an_unknown_reason() -> None:
    broke = AccountSnapshot(D("100"), D("0"), D("0"), D("-150"), 0)
    kw = {"now": NOW, "entry": D(2000), "stop": D(1995), "risk_reward": D(2)}
    assert explain("RISK_NO_EQUITY", broke, LIMITS, **kw) == "equity -50.00 leaves nothing to risk"
    assert explain("SOMETHING_NEW", broke, LIMITS, **kw) == "SOMETHING_NEW"
    assert explain(None, broke, LIMITS, **kw) == "risk check"


def test_profit_lock_needs_a_level_and_a_positive_risk() -> None:
    assert check_levels([]) == "at least one level"
    lock = ProfitLock(((1.0, 0.0),), "R")
    # A zero risk (stop at the fill) cannot be measured in R: the stop stays where it is.
    assert tightened(1995.0, 2000.0, True, lock, 0.0, 2010.0) == 1995.0


def test_prop_new_trade_checks() -> None:
    rules = PropRules(D(12_000), D(2_400), D(4_800))
    calm = PropState(D(12_000), D(12_000), D(0), D(0))
    assert check_new_trade(PropRules(D(12_000), D(0), D(0)), calm, D(5_000)) is None  # off
    # Already past the daily cap: refused before any worst case is computed.
    hit = PropState(D(11_000), D(10_000), D(-1_000), D(0))
    assert check_new_trade(rules, hit, D(1)) == PROP_DAILY_LIMIT
    # Within the daily cap today, but the worst case crosses the total cap.
    deep = PropState(D(9_000), D(9_000), D(0), D(0))
    assert check_new_trade(rules, deep, D(900)) == PROP_TOTAL_LIMIT
