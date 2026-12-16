"""Coordination between strategies (app.risk.exposure): the pure book check."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.execution.base import BrokerPosition, Side
from app.models.execution import Execution
from app.risk.exposure import Exposure, check, describe, live_book, position_risk, same_instrument

D = Decimal
AT = datetime(2026, 12, 16, 8, 15, tzinfo=UTC)
BAL = D(10_000)


def pos(direction: str, risk: str | None = "50", kind: str = "position") -> Exposure:
    return Exposure(kind, direction, D(risk) if risk is not None else None, "x")  # type: ignore[arg-type]


def sig(direction: str, close: datetime = AT, executed: bool = False) -> Exposure:
    return Exposure("signal", direction, D(50), "s1", "ai_scalper", close, executed)


def run(book, direction="BUY", risk="50", pct=1.0, close=AT):  # type: ignore[no-untyped-def]
    return check(book, direction, D(risk), balance=BAL, max_direction_percent=pct, close_time=close)


def test_empty_book_allows_the_trade() -> None:
    assert run([]) is None


def test_never_against_an_open_position_ours_or_by_hand() -> None:
    for kind in ("position", "external", "order", "signal"):
        c = run([pos("SELL", kind=kind)])
        assert c is not None and c.code == "CONFLICT_OPPOSITE", kind


def test_positions_are_listed_before_signals() -> None:
    c = run([sig("SELL"), pos("SELL", kind="external"), pos("SELL")])
    assert c is not None and [x.kind for x in c.against] == ["position", "external", "signal"]
    assert describe(c).startswith("against the open position SELL")


def test_simultaneous_only_when_every_opposite_item_is_an_unsent_signal_of_this_close() -> None:
    assert run([sig("SELL")]).simultaneous  # type: ignore[union-attr]
    assert not run([sig("SELL", executed=True)]).simultaneous  # type: ignore[union-attr]
    assert not run([sig("SELL", AT - timedelta(minutes=5))]).simultaneous  # type: ignore[union-attr]
    assert not run([sig("SELL"), pos("SELL")]).simultaneous  # type: ignore[union-attr]
    assert not run([sig("SELL")], close=None).simultaneous  # type: ignore[union-attr]


def test_same_side_within_the_cap_is_allowed() -> None:
    assert run([pos("BUY", "50")], risk="50") is None  # 100 = 1 % of 10 000


def test_same_side_over_the_cap_is_refused() -> None:
    c = run([pos("BUY", "50")], risk="51")
    assert c is not None and c.code == "EXPOSURE_DIRECTION_CAP"
    assert c.detail["open_risk"] == 50 and c.detail["cap"] == 100
    assert "cap 100.00" in describe(c)


def test_one_trade_alone_is_left_to_the_per_trade_limits() -> None:
    """The minimum lot on a small account may risk more than 1 %: alone it passes, never stacked."""
    assert run([], risk="150") is None
    assert run([pos("BUY", "0")], risk="150") is None
    c = run([pos("BUY", "1")], risk="150")
    assert c is not None and c.code == "EXPOSURE_DIRECTION_CAP"


def test_break_even_positions_risk_nothing() -> None:
    assert run([pos("BUY", "0"), pos("BUY", "0")], risk="100") is None


def test_a_position_without_stop_makes_the_side_unbounded() -> None:
    c = run([pos("BUY", None)], risk="1")
    assert c is not None and c.code == "EXPOSURE_DIRECTION_CAP" and c.detail["unbounded"]
    assert "without a stop" in describe(c)


def test_cap_zero_turns_the_cap_off_but_never_the_opposite_rule() -> None:
    assert run([pos("BUY", None)], risk="5000", pct=0) is None
    assert run([pos("SELL")], pct=0).code == "CONFLICT_OPPOSITE"  # type: ignore[union-attr]


def test_position_risk_from_the_entry() -> None:
    assert position_risk("BUY", D(2000), D(1995), D("0.10")) == D(50)
    assert position_risk("SELL", D(2000), D(2004), D("0.10")) == D(40)
    assert position_risk("BUY", D(2000), D(2001), D("0.10")) == 0  # stop in profit
    assert position_risk("BUY", D(2000), None, D("0.10")) is None
    assert position_risk("BUY", D(2000), D(1990), D(1), value_per_lot=D(10)) == D(100)


def test_broker_names_for_gold() -> None:
    for name in ("XAUUSD", "XAUUSD.e", "xauusdm", "GOLD", "GOLD.pro"):
        assert same_instrument(name, "XAUUSD"), name
    assert not same_instrument("XAGUSD", "XAUUSD")
    assert not same_instrument("EURUSD", "XAUUSD")


def bp(
    ticket: str, side: Side, symbol: str = "XAUUSD.e", stop: str | None = "1995"
) -> BrokerPosition:
    return BrokerPosition(
        ticket, symbol, side, D("0.10"), D(2000), D(stop) if stop else None, None, D(0), ""
    )


def test_live_book_reads_the_symbol_only_and_counts_unfilled_orders_once() -> None:
    import uuid

    filled = Execution(
        signal_id=uuid.uuid4(), side="BUY", status="pending", ticket="7", risk_amount=D(30)
    )
    resting = Execution(
        signal_id=uuid.uuid4(), side="BUY", status="pending", ticket="8", risk_amount=D(20)
    )
    book = live_book(
        [bp("7", "BUY"), bp("9", "BUY", symbol="EURUSD")],
        [bp("100", "SELL", stop=None), bp("101", "SELL", symbol="XAGUSD")],
        [filled, resting],
        "XAUUSD.e",
        D(100),
    )
    assert [(x.kind, x.ref) for x in book] == [
        ("position", "7"),
        ("external", "100"),
        ("order", str(resting.signal_id)),  # the filled order is the position above
    ]
    assert book[0].risk == D(50) and book[1].risk is None and book[2].risk == D(20)
