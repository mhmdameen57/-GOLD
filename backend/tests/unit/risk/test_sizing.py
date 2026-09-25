from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.risk.sizing import (
    MAX_RISK_PERCENT,
    SizingError,
    SymbolSpec,
    position_size,
    risk_amount,
    to_decimal,
)


@pytest.mark.parametrize(
    ("balance", "risk", "entry", "stop", "expected"),
    [
        ("10000", "1", "2650.00", "2640.00", "0.10"),  # the BUILD_PLAN example: $100 / ($10 × 100)
        ("10000", "1", "2650.00", "2660.00", "0.10"),  # short: distance is absolute
        ("10000", "1", "2650.00", "2643.00", "0.14"),  # 0.142857… rounds DOWN
        ("10000", "2", "2650.00", "2649.00", "2.00"),
        ("250", "1", "2650.00", "2640.00", "0"),  # 0.0025 lots < min lot → no trade
        ("1000000", "2", "2650.00", "2649.99", "50"),  # capped at the symbol max lot
    ],
)
def test_position_size_table(balance: str, risk: str, entry: str, stop: str, expected: str) -> None:
    assert position_size(D(balance), D(risk), D(entry), D(stop)) == D(expected)


def test_user_max_lot_cap() -> None:
    assert position_size(D("10000"), D("2"), D("2650"), D("2649"), max_lot=D("0.5")) == D("0.5")


@pytest.mark.parametrize("risk", ["0", "-1", "2.01", "5"])
def test_risk_percent_is_capped_at_two(risk: str) -> None:
    with pytest.raises(SizingError):
        position_size(D("10000"), D(risk), D("2650"), D("2640"))


def test_invalid_inputs() -> None:
    with pytest.raises(SizingError):
        position_size(D("10000"), D("1"), D("2650"), D("2650"))
    with pytest.raises(SizingError):
        position_size(D("0"), D("1"), D("2650"), D("2640"))


def test_to_decimal_avoids_float_noise() -> None:
    assert to_decimal(0.1) == D("0.1")
    assert to_decimal(D("1.5")) == D("1.5")


@given(
    balance=st.decimals(min_value="100", max_value="10000000", places=2),
    risk=st.decimals(min_value="0.01", max_value=MAX_RISK_PERCENT, places=2),
    entry=st.decimals(min_value="1000", max_value="5000", places=2),
    distance=st.decimals(min_value="0.05", max_value="200", places=2),
    short=st.booleans(),
)
def test_property_actual_risk_never_exceeds_budget(
    balance: D, risk: D, entry: D, distance: D, short: bool
) -> None:
    stop = entry + distance if short else entry - distance
    spec = SymbolSpec()
    lots = position_size(balance, risk, entry, stop, spec)
    assert lots >= 0
    assert lots % spec.lot_step == 0
    assert lots <= spec.max_lot
    if lots:
        assert lots >= spec.min_lot
        assert risk_amount(lots, entry, stop) <= balance * risk / 100
        # …and one more step would exceed it (unless capped): sizing is as large as allowed.
        if lots < spec.max_lot:
            assert risk_amount(lots + spec.lot_step, entry, stop) > balance * risk / 100
