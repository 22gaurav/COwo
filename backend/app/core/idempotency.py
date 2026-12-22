"""Idempotency-Key support.

Short operations claim the key inside their own transaction: a concurrent duplicate waits on the unique
index, then sees the committed response. Streams commit the claim first, because they outlive a transaction.
"""

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Header
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models import IdempotencyKey

REPLAY_WINDOW = timedelta(hours=24)
STREAM_LEASE = timedelta(minutes=10)
_VALID = re.compile(r"^[A-Za-z0-9_.:\-]{8,200}$")


def idempotency_key(value: str | None = Header(default=None, alias="Idempotency-Key")) -> str:
    if value is None:
        raise AppError(400, "IDEMPOTENCY_KEY_REQUIRED", "Send an Idempotency-Key header")
    if not _VALID.fullmatch(value):
        raise AppError(
            400, "IDEMPOTENCY_KEY_INVALID", "Idempotency-Key must be 8-200 letters, digits or _.:-"
        )
    return value


def request_hash(endpoint: str, payload: Any) -> str:
    canonical = json.dumps([endpoint, payload], sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class Idempotent:
    def __init__(
        self, db: AsyncSession, actor: str, key: str, workspace_id: uuid.UUID, endpoint: str, payload: Any
    ):
        self.db = db
        self.key = f"{actor}:{key}"
        self.workspace_id = workspace_id
        self.endpoint = endpoint
        self.hash = request_hash(endpoint, payload)

    async def claim(self, lease: timedelta = REPLAY_WINDOW) -> tuple[int, dict[str, Any]] | None:
        """None: go ahead. Otherwise the stored (status, body) of the first request."""
        now = datetime.now(UTC)
        await self.db.execute(
            delete(IdempotencyKey).where(IdempotencyKey.key == self.key, IdempotencyKey.expires_at < now)
        )
        inserted = await self.db.scalar(
            insert(IdempotencyKey)
            .values(
                key=self.key,
                workspace_id=self.workspace_id,
                endpoint=self.endpoint,
                request_hash=self.hash,
                status="in_progress",
                expires_at=now + lease,
            )
            .on_conflict_do_nothing()
            .returning(IdempotencyKey.key)
        )
        if inserted:
            return None
        row = await self.db.scalar(
            select(IdempotencyKey)
            .where(IdempotencyKey.key == self.key)
            .execution_options(populate_existing=True)
        )
        if row is None or (row.status == "in_progress" and row.request_hash == self.hash):
            raise AppError(409, "IDEMPOTENCY_IN_PROGRESS", "The first request with this key is still running")
        if row.request_hash != self.hash:
            raise AppError(
                422, "IDEMPOTENCY_KEY_REUSED", "This Idempotency-Key was used for a different request"
            )
        return row.response_code or 200, row.response_body or {}

    async def complete(self, status: int, body: dict[str, Any], db: AsyncSession | None = None) -> None:
        await (db or self.db).execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.key == self.key)
            .values(
                status="completed",
                response_code=status,
                response_body=body,
                expires_at=datetime.now(UTC) + REPLAY_WINDOW,
            )
        )

    async def release(self, db: AsyncSession | None = None) -> None:
        """Forget the key after a failure that had no effect, so the client may retry with it."""
        await (db or self.db).execute(delete(IdempotencyKey).where(IdempotencyKey.key == self.key))
