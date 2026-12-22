import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.scrub import scrub
from app.models import AuditEvent


def record_audit(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: uuid.UUID | None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Joins the caller's transaction. Payloads are scrubbed, and must never hold message content."""
    db.add(
        AuditEvent(
            workspace_id=workspace_id,
            actor_id=actor_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload=scrub(payload or {}),
        )
    )
