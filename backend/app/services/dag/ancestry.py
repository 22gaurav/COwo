"""Message DAG reads. A branch is only a pointer (`head_message_id`); history is the parent chain."""

import uuid

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models import Branch, Message

MAX_CONTEXT_DEPTH = 200
MAX_DELTA = 1000

_uuid = UUID(as_uuid=True)


def _walk(sql: str, **uuid_params: str):
    names = [n for n in ("start", "ws", "stop_at", "wanted") if f":{n}" in sql]
    return text(sql).bindparams(*(bindparam(n, type_=_uuid) for n in names)).columns(id=_uuid)


# Model context: newest to oldest, stopping at the first compaction node (included) or the depth cap.
_CONTEXT = _walk("""
WITH RECURSIVE ancestry AS (
    SELECT id, parent_message_id, role, 0 AS depth
    FROM messages WHERE id = :start AND workspace_id = :ws
  UNION ALL
    SELECT m.id, m.parent_message_id, m.role, a.depth + 1
    FROM messages m JOIN ancestry a ON m.id = a.parent_message_id
    WHERE a.role <> 'compaction' AND a.depth + 1 < :max_depth
)
SELECT id FROM ancestry ORDER BY depth DESC
""")

# Raw history: walks through compaction nodes, which stay in place for auditability.
_HISTORY = _walk("""
WITH RECURSIVE ancestry AS (
    SELECT id, parent_message_id, 0 AS depth
    FROM messages WHERE id = :start AND workspace_id = :ws
  UNION ALL
    SELECT m.id, m.parent_message_id, a.depth + 1
    FROM messages m JOIN ancestry a ON m.id = a.parent_message_id
    WHERE a.depth + 1 < :max_depth
)
SELECT id FROM ancestry ORDER BY depth DESC
""")

# Branch delta: stops strictly before the fork point.
_DELTA = _walk("""
WITH RECURSIVE delta AS (
    SELECT id, parent_message_id, 0 AS depth
    FROM messages WHERE id = :start AND workspace_id = :ws AND id IS DISTINCT FROM :stop_at
  UNION ALL
    SELECT m.id, m.parent_message_id, d.depth + 1
    FROM messages m JOIN delta d ON m.id = d.parent_message_id
    WHERE m.id IS DISTINCT FROM :stop_at AND d.depth + 1 < :max_depth
)
SELECT id FROM delta ORDER BY depth DESC
""")

_CONTAINS = text("""
WITH RECURSIVE ancestry AS (
    SELECT id, parent_message_id FROM messages WHERE id = :start AND workspace_id = :ws
  UNION ALL
    SELECT m.id, m.parent_message_id
    FROM messages m JOIN ancestry a ON m.id = a.parent_message_id
    WHERE a.id <> :wanted
)
SELECT EXISTS (SELECT 1 FROM ancestry WHERE id = :wanted)
""").bindparams(*(bindparam(n, type_=_uuid) for n in ("start", "ws", "wanted")))


async def _load(db: AsyncSession, ids: list[uuid.UUID]) -> list[Message]:
    if not ids:
        return []
    rows = {m.id: m for m in await db.scalars(select(Message).where(Message.id.in_(ids)))}
    return [rows[i] for i in ids]


async def context_ancestry(
    db: AsyncSession, branch: Branch, max_depth: int = MAX_CONTEXT_DEPTH
) -> list[Message]:
    """What the model sees, oldest first."""
    if branch.head_message_id is None:
        return []
    ids = await db.scalars(
        _CONTEXT, {"start": branch.head_message_id, "ws": branch.workspace_id, "max_depth": max_depth}
    )
    return await _load(db, list(ids))


async def is_ancestor(db: AsyncSession, branch: Branch, message_id: uuid.UUID) -> bool:
    if branch.head_message_id is None:
        return False
    return bool(
        await db.scalar(
            _CONTAINS, {"start": branch.head_message_id, "ws": branch.workspace_id, "wanted": message_id}
        )
    )


async def history_page(
    db: AsyncSession, branch: Branch, before: uuid.UUID | None, limit: int
) -> tuple[list[Message], bool]:
    """A page of raw history, oldest first, and whether older messages remain."""
    start = branch.head_message_id
    if before is not None:
        # The id comes from the client: only continue from a message this branch really contains.
        if not await is_ancestor(db, branch, before):
            raise AppError(400, "INVALID_CURSOR", "Invalid pagination cursor")
        start = (await db.get_one(Message, before)).parent_message_id
    if start is None:
        return [], False
    ids = list(
        await db.scalars(_HISTORY, {"start": start, "ws": branch.workspace_id, "max_depth": limit + 1})
    )
    more = len(ids) > limit
    return await _load(db, ids[-limit:]), more


async def branch_delta(db: AsyncSession, branch: Branch) -> list[Message]:
    """Messages unique to this branch, oldest first."""
    if branch.head_message_id is None:
        return []
    ids = list(
        await db.scalars(
            _DELTA,
            {
                "start": branch.head_message_id,
                "ws": branch.workspace_id,
                "stop_at": branch.fork_message_id,
                "max_depth": MAX_DELTA + 1,
            },
        )
    )
    if len(ids) > MAX_DELTA:
        raise AppError(413, "BRANCH_TOO_LONG", f"A branch can hold at most {MAX_DELTA} messages to be merged")
    return await _load(db, ids)
