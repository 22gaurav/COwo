"""Workspace roles and branch visibility. Every REST route and WebSocket goes through these checks."""

import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.core.errors import AppError, forbidden, not_found
from app.models import Branch, Workspace, WorkspaceMember

ROLE_RANK = {"viewer": 0, "editor": 1, "admin": 2, "owner": 3}


def has_role(member: WorkspaceMember, minimum: str) -> bool:
    return ROLE_RANK[member.role] >= ROLE_RANK[minimum]


async def require_member(
    db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, minimum: str = "viewer"
) -> WorkspaceMember:
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.status == "active",
        )
    )
    # Same answer for "no such workspace" and "not yours", so ids cannot be probed.
    if member is None:
        raise forbidden("You are not a member of this workspace")
    if not has_role(member, minimum):
        raise forbidden(f"This action needs the {minimum} role")
    return member


async def get_workspace(db: AsyncSession, workspace_id: uuid.UUID) -> Workspace:
    workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        raise not_found("Workspace")
    return workspace


def visible_branches(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Private branches are visible to their owner only. Admins get no exception."""
    return and_(Branch.deleted_at.is_(None), or_(Branch.visibility == "team", Branch.owner_id == user_id))


def can_see_branch(branch: Branch, user_id: uuid.UUID) -> bool:
    return branch.visibility == "team" or branch.owner_id == user_id


async def require_branch(
    db: AsyncSession, branch_id: uuid.UUID, user_id: uuid.UUID, minimum: str = "viewer"
) -> tuple[Branch, WorkspaceMember]:
    branch = await db.get(Branch, branch_id)
    if branch is None or branch.deleted_at is not None:
        raise not_found("Branch")
    member = await require_member(db, branch.workspace_id, user_id, minimum)
    if not can_see_branch(branch, user_id):
        raise forbidden("This branch is private")
    return branch, member


def require_writable(branch: Branch) -> None:
    if branch.status in ("merged", "archived"):
        raise AppError(
            409, "BRANCH_READ_ONLY", f"This branch is {branch.status}. Fork it to continue the conversation."
        )
