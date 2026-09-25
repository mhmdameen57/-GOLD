"""Audit trail for every financial decision (FR-RSK-11, NFR-12)."""

from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog

log = structlog.get_logger()


async def audit(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    entity: str | None = None,
    entity_id: str | None = None,
    reason: str | None = None,
    payload: dict[str, Any] | None = None,
) -> AuditLog:
    """Record an audit entry in the caller's transaction.

    `actor` is `user:<id>` or `system:<service>`; `action` is dotted, e.g. `signal.rejected`.
    The caller commits, so the audit row succeeds or fails together with the decision it records.
    """
    entry = AuditLog(
        actor=actor,
        action=action,
        entity=entity,
        entity_id=entity_id,
        reason=reason,
        payload=payload,
    )
    session.add(entry)
    await session.flush()
    log.info("audit", actor=actor, action=action, entity=entity, entity_id=entity_id, reason=reason)
    return entry
