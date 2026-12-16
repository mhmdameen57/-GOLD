"""C4: the last check before an order reaches the broker is against the account as it really is,
our positions and those opened by hand in the terminal."""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.execution.base import BrokerPosition
from app.models.audit import AuditLog
from tests.unit.execution.test_execution import add_signal, refused


def hand(side: str, *, symbol="XAUUSD", lots="0.05", stop: str | None = None) -> BrokerPosition:  # type: ignore[no-untyped-def]
    return BrokerPosition(
        "77", symbol, side, Decimal(lots), Decimal("2001"), Decimal(stop) if stop else None, None,
        Decimal("0"), "", datetime(2026, 12, 16, 9, 0, tzinfo=UTC),
    )  # fmt: skip


async def test_a_position_opened_by_hand_blocks_the_other_side(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.external = [hand("SELL")]
    sid = await add_signal(sessions)
    assert await refused(service, sid) == "CONFLICT_OPPOSITE"
    assert broker.orders == []
    async with sessions() as s:
        log = (
            await s.scalars(select(AuditLog).where(AuditLog.reason == "CONFLICT_OPPOSITE"))
        ).one()
    assert "SELL" in log.payload["message"] and "external" in log.payload["message"]


async def test_another_instrument_opened_by_hand_is_ignored(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.external = [hand("SELL", symbol="EURUSD")]
    e = await service.execute(await add_signal(sessions), "user:test")
    assert e.status == "open"


async def test_our_own_open_trade_blocks_the_opposite_signal(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    first = await service.execute(await add_signal(sessions), "user:test")
    assert first.status == "open"
    sell = await add_signal(
        sessions, direction="SELL", entry=Decimal("2000"), stop_loss=Decimal("2005"),
        take_profits={"values": [1990.0, 1980.0]},
    )  # fmt: skip
    assert await refused(service, sell) == "CONFLICT_OPPOSITE"
    assert len(broker.orders) == 1


async def test_risk_on_one_side_is_capped(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    """$10,000 × 1 % = $100: a hand BUY risking $50 plus our $47.70 fits, an unbounded one does not."""
    broker.external = [hand("BUY", lots="0.10", stop="1996")]  # 5 × 0.10 × 100 = $50
    assert (await service.execute(await add_signal(sessions), "user:test")).status == "open"
    # now $50 + $47.70 are open on the BUY side: the next 0.5 % does not fit
    assert await refused(service, await add_signal(sessions)) == "EXPOSURE_DIRECTION_CAP"


async def test_a_hand_position_without_a_stop_caps_its_side(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    broker.external = [hand("BUY")]
    assert await refused(service, await add_signal(sessions)) == "EXPOSURE_DIRECTION_CAP"


async def test_no_cap_when_set_to_zero(service, sessions, broker, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "max_direction_risk_percent", 0.0)
    broker.external = [hand("BUY")]
    assert (await service.execute(await add_signal(sessions), "user:test")).status == "open"
