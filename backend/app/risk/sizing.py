"""Position sizing (FR-RSK-01/02). Decimal only — money never touches float here.

    lot = floor_to_step( (balance × risk%) / (|entry − stop| × contract_size) )

Rounding is always DOWN, so the money actually at risk never exceeds the requested risk.
"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

MAX_RISK_PERCENT = Decimal("2")  # hard cap, not configurable (FR-RSK-01)


@dataclass(frozen=True)
class SymbolSpec:
    """The defaults are XAUUSD at 100 oz per lot in a USD account. Live, the broker's own spec
    replaces them (BrokerExecution.symbol_spec): brokers sell gold in 1, 10 or 100 oz lots and
    accounts are not always in USD."""

    # Account money one lot gains or loses when the price moves by 1.0: the contract size times
    # the conversion to the account currency (100 for 100 oz in a USD account).
    contract_size: Decimal = Decimal("100")
    lot_step: Decimal = Decimal("0.01")
    min_lot: Decimal = Decimal("0.01")
    max_lot: Decimal = Decimal("50")


XAUUSD = SymbolSpec()


class SizingError(ValueError):
    pass


def to_decimal(value: float | int | str | Decimal) -> Decimal:
    # str() first: Decimal(0.1) would carry binary noise (0.1000000000000000055…).
    return value if isinstance(value, Decimal) else Decimal(str(value))


def position_size(
    balance: Decimal,
    risk_percent: Decimal,
    entry: Decimal,
    stop: Decimal,
    spec: SymbolSpec = XAUUSD,
    *,
    max_lot: Decimal | None = None,
) -> Decimal:
    """Lots to trade, or Decimal(0) when even the minimum lot would exceed the risk budget."""
    if risk_percent <= 0 or risk_percent > MAX_RISK_PERCENT:
        raise SizingError(f"risk_percent must be in (0, {MAX_RISK_PERCENT}]")
    if balance <= 0:
        raise SizingError("balance must be positive")
    distance = abs(entry - stop)
    if distance == 0:
        raise SizingError("stop must differ from entry")

    budget = balance * risk_percent / Decimal(100)
    raw = budget / (distance * spec.contract_size)
    lots = (raw / spec.lot_step).to_integral_value(rounding=ROUND_DOWN) * spec.lot_step
    cap = min(spec.max_lot, max_lot) if max_lot is not None else spec.max_lot
    lots = min(lots, cap)
    return lots if lots >= spec.min_lot else Decimal(0)


def risk_amount(lots: Decimal, entry: Decimal, stop: Decimal, spec: SymbolSpec = XAUUSD) -> Decimal:
    """Money lost if the stop is hit (before costs)."""
    return lots * abs(entry - stop) * spec.contract_size
