"""Branch writes: append, fork, and the version bookkeeping behind "behind main by N merges"."""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, not_found
from app.core.ids import uuid7
from app.models import Branch, Message, Workspace
from app.services.billing.provider import lock_subscription
from app.services.dag.ancestry import is_ancestor
from app.services.llm_router.tokens import estimate_tokens


def is_main(branch: Branch) -> bool:
    return branch.parent_branch_id is None


async def lock_branch(db: AsyncSession, branch_id: uuid.UUID) -> Branch:
    branch = await db.scalar(
        select(Branch)
        .where(Branch.id == branch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if branch is None:
        raise not_found("Branch")
    return branch


async def main_branch(db: AsyncSession, workspace_id: uuid.UUID) -> Branch:
    branch = await db.scalar(
        select(Branch)
        .join(Workspace, Workspace.main_branch_id == Branch.id)
        .where(Workspace.id == workspace_id)
        .execution_options(populate_existing=True)
    )
    if branch is None:
        raise not_found("Main branch")
    return branch


async def append_message(
    db: AsyncSession,
    branch: Branch,
    *,
    role: str,
    content: str,
    author_id: uuid.UUID | None = None,
    meta: dict[str, Any] | None = None,
    token_count: int | None = None,
    message_id: uuid.UUID | None = None,
    origin_message_id: uuid.UUID | None = None,
) -> Message:
    """Adds a message at the head. The caller holds the row lock from `lock_branch`.

    Every message records which version of main its context reflects. Forking from an old message
    therefore starts at the right base version, however much main has moved since.
    """
    message = Message(
        id=message_id or uuid7(),
        workspace_id=branch.workspace_id,
        branch_id=branch.id,
        parent_message_id=branch.head_message_id,
        origin_message_id=origin_message_id,
        role=role,
        author_id=author_id,
        content=content,
        token_count=estimate_tokens(content) if token_count is None else token_count,
        meta={
            **(meta or {}),
            "main_version": branch.version if is_main(branch) else branch.base_main_version,
        },
    )
    db.add(message)
    await db.flush()
    branch.head_message_id = message.id
    await db.flush()
    return message


async def ensure_branch_slot(db: AsyncSession, workspace_id: uuid.UUID) -> None:
    """The subscription lock makes the limit hold when several people fork at once."""
    sub = await lock_subscription(db, workspace_id)
    active = await db.scalar(
        select(func.count())
        .select_from(Branch)
        .where(
            Branch.workspace_id == workspace_id,
            Branch.parent_branch_id.is_not(None),
            Branch.deleted_at.is_(None),
            Branch.status.in_(("active", "open_pr")),
        )
    )
    if (active or 0) >= sub.max_active_branches:
        raise AppError(
            409,
            "BRANCH_LIMIT_REACHED",
            f"This plan allows {sub.max_active_branches} active branches. Merge or archive one first.",
        )


async def fork_branch(
    db: AsyncSession,
    parent: Branch,
    *,
    actor_id: uuid.UUID,
    title: str,
    visibility: str,
    domain_role: str = "general",
    owned_paths: list[str] | None = None,
    from_message_id: uuid.UUID | None = None,
    model_provider: str | None = None,
    model_name: str | None = None,
    assigned_to_user_id: uuid.UUID | None = None,
) -> Branch:
    """O(1): inserts one `branches` row and copies no messages."""
    if parent.visibility == "private" and visibility != "private":
        raise AppError(
            409,
            "PRIVATE_PARENT",
            "A fork of a private branch starts private, because it contains the private messages.",
        )
    await ensure_branch_slot(db, parent.workspace_id)
    fork_point = from_message_id or parent.head_message_id
    base_version = parent.version if is_main(parent) else parent.base_main_version
    if fork_point is not None and fork_point != parent.head_message_id:
        if not await is_ancestor(db, parent, fork_point):
            raise AppError(422, "INVALID_FORK_POINT", "That message is not part of this branch")
        base_version = (await db.get_one(Message, fork_point)).meta["main_version"]
    branch = Branch(
        id=uuid7(),
        workspace_id=parent.workspace_id,
        title=title,
        domain_role=domain_role,
        owned_paths=owned_paths or [],
        parent_branch_id=parent.id,
        fork_message_id=fork_point,
        head_message_id=fork_point,
        base_main_version=base_version,
        owner_id=actor_id,
        assigned_to_user_id=assigned_to_user_id,
        visibility=visibility,
        model_provider=model_provider or parent.model_provider,
        model_name=model_name or parent.model_name,
    )
    db.add(branch)
    await db.flush()
    return branch
