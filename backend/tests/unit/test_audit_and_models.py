from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.audit import audit
from app.models import AuditLog, User, UserSettings


async def test_audit_write_and_read(session):
    await audit(
        session,
        actor="system:risk",
        action="signal.rejected",
        entity="signal",
        entity_id="sig-1",
        reason="RISK_DAILY_LIMIT",
        payload={"daily_loss_pct": 3.1},
    )
    await session.commit()

    row = (await session.execute(select(AuditLog))).scalar_one()
    assert row.actor == "system:risk"
    assert row.action == "signal.rejected"
    assert row.reason == "RISK_DAILY_LIMIT"
    assert row.payload == {"daily_loss_pct": 3.1}
    assert row.time is not None


async def _user(session, email: str = "a@example.com") -> User:
    user = User(email=email, password_hash="x")
    session.add(user)
    await session.flush()
    return user


async def test_settings_defaults(session):
    user = await _user(session)
    session.add(UserSettings(user_id=user.id))
    await session.commit()
    s = (await session.execute(select(UserSettings))).scalar_one()
    assert s.risk_percent == Decimal("1.00")
    assert s.daily_loss_limit_percent == Decimal("3.00")
    assert s.max_open_trades == 2
    assert s.execution_mode == "signals_only"


async def test_risk_above_two_percent_is_rejected_by_db(session):
    user = await _user(session)
    session.add(UserSettings(user_id=user.id, risk_percent=Decimal("2.01")))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_email_must_be_lowercase(session):
    session.add(User(email="A@Example.com", password_hash="x"))
    with pytest.raises(IntegrityError):
        await session.commit()
