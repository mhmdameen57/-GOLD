"""Server-side password reset (app.users): rules, 2FA, sessions signed out, audit."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.security import hash_password, verify_password
from app.models.audit import AuditLog
from app.models.user import RefreshToken, User
from app.users import list_users, reset_password


async def test_reset_password(sessions) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        user = User(
            email="owner@example.com",
            password_hash=hash_password("Old-password-1"),
            role="admin",
            two_factor_enabled=True,
        )
        s.add(user)
        await s.flush()
        s.add(
            RefreshToken(
                user_id=user.id,
                family_id=user.id,
                token_hash="h",
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        await s.commit()

    assert await reset_password(sessions, "owner@example.com", "short") == [
        "too_short",
        "needs_digit",
    ]
    with pytest.raises(LookupError):
        await reset_password(sessions, "nobody@example.com", "New-password-42")

    assert (
        await reset_password(sessions, " Owner@Example.com ", "New-password-42", disable_2fa=True)
        == []
    )
    async with sessions() as s:
        user = await s.scalar(select(User))
        assert verify_password(user.password_hash, "New-password-42")[0]
        assert not verify_password(user.password_hash, "Old-password-1")[0]
        assert user.two_factor_enabled is False
        token = await s.scalar(select(RefreshToken))
        assert token.revoked_at is not None  # signed out everywhere
        assert await s.scalar(select(AuditLog.action)) == "user.password_reset"
    assert [u.email for u in await list_users(sessions)] == ["owner@example.com"]
