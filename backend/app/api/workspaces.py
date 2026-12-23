import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    AuditOut,
    MemberInvite,
    MemberOut,
    MemberPatch,
    MemberRemoved,
    Page,
    UserOut,
    WorkspaceCreate,
    WorkspaceDetail,
    WorkspaceOut,
    WorkspacePatch,
)
from app.core.auth import current_user
from app.core.errors import AppError, forbidden, not_found
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, paginate, split_page
from app.core.rbac import get_workspace, has_role, require_member
from app.db.session import get_db
from app.models import ApiKey, AuditEvent, Branch, User, Workspace, WorkspaceMember
from app.services.agent_runner.control import driver_left
from app.services.audit import record_audit
from app.services.chat import registry
from app.services.llm_router.catalog import validate_choice
from app.services.realtime.hub import hub
from app.services.workspaces import add_member, create_workspace

router = APIRouter(tags=["workspaces"])


def member_out(member: WorkspaceMember, user: User) -> MemberOut:
    return MemberOut(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=member.role,  # type: ignore[arg-type]
        domain_role=member.domain_role,  # type: ignore[arg-type]
        status=member.status,
        member_monthly_cap_micro_usd=member.member_monthly_cap_micro_usd,
        joined_at=member.joined_at,
    )


async def _detail(db: AsyncSession, workspace: Workspace, me: WorkspaceMember) -> WorkspaceDetail:
    rows = await db.execute(
        select(WorkspaceMember, User)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace.id)
        .order_by(WorkspaceMember.joined_at, WorkspaceMember.id)
    )
    # Removed members stay listed so old messages still show who wrote them.
    return WorkspaceDetail(
        workspace=WorkspaceOut.model_validate(workspace),
        my_role=me.role,  # type: ignore[arg-type]
        members=[member_out(m, u) for m, u in rows],
    )


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(current_user)) -> User:
    return user


@router.get("/workspaces", response_model=list[WorkspaceOut])
async def list_workspaces(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> list[Workspace]:
    rows = await db.scalars(
        select(Workspace)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(WorkspaceMember.user_id == user.id, WorkspaceMember.status == "active")
        .order_by(Workspace.created_at)
        .limit(MAX_LIMIT)
    )
    return list(rows)


@router.post("/workspaces", response_model=WorkspaceDetail, status_code=201)
async def create(
    body: WorkspaceCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> WorkspaceDetail:
    workspace = await create_workspace(db, user, body.name)
    await db.commit()
    return await _detail(db, workspace, await require_member(db, workspace.id, user.id))


@router.get("/workspaces/{workspace_id}", response_model=WorkspaceDetail)
async def get_one(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> WorkspaceDetail:
    member = await require_member(db, workspace_id, user.id)
    return await _detail(db, await get_workspace(db, workspace_id), member)


@router.patch("/workspaces/{workspace_id}", response_model=WorkspaceDetail)
async def patch_workspace(
    workspace_id: uuid.UUID,
    body: WorkspacePatch,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceDetail:
    member = await require_member(db, workspace_id, user.id, "admin")
    workspace = await get_workspace(db, workspace_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if "default_provider" in changes or "default_model" in changes:
        validate_choice(changes.get("default_provider", ""), changes.get("default_model", ""))
    for field, value in changes.items():
        setattr(workspace, field, value)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="workspace.updated",
        target_type="workspace",
        target_id=workspace_id,
        payload={"fields": sorted(changes)},
    )
    await db.commit()
    return await _detail(db, workspace, member)


async def _load_target(
    db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, actor: WorkspaceMember
) -> tuple[WorkspaceMember, User]:
    row = (
        await db.execute(
            select(WorkspaceMember, User)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.status == "active",
            )
            .with_for_update(of=WorkspaceMember)
        )
    ).one_or_none()
    if row is None:
        raise not_found("Member")
    if row[0].role in ("owner", "admin") and actor.role != "owner" and row[0].user_id != actor.user_id:
        raise forbidden("Only an owner can manage admins and owners")
    return row[0], row[1]


async def _ensure_not_last_owner(db: AsyncSession, workspace_id: uuid.UUID) -> None:
    # Locking the workspace row serialises concurrent demotions of two different owners.
    await db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    owners = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.status == "active",
        )
    )
    if (owners or 0) <= 1:
        raise AppError(409, "LAST_OWNER", "Make someone else an owner first")


@router.post("/workspaces/{workspace_id}/members/invite", response_model=MemberOut, status_code=201)
async def invite(
    workspace_id: uuid.UUID,
    body: MemberInvite,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> MemberOut:
    actor = await require_member(db, workspace_id, user.id, "admin")
    if body.role == "admin" and actor.role != "owner":
        raise forbidden("Only an owner can add an admin")
    member = await add_member(db, workspace_id, body.email, body.display_name, body.role, body.domain_role)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="member.invited",
        target_type="user",
        target_id=member.user_id,
        payload={"role": body.role, "domain_role": body.domain_role},
    )
    await db.commit()
    await db.refresh(member)
    invited = await db.get_one(User, member.user_id)
    await hub.broadcast(workspace_id, "member_updated", {"user_id": str(member.user_id)})
    return member_out(member, invited)


@router.patch("/workspaces/{workspace_id}/members/{user_id}", response_model=MemberOut)
async def patch_member(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    body: MemberPatch,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> MemberOut:
    actor = await require_member(db, workspace_id, user.id, "admin")
    if body.role is not None:
        await db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    member, target = await _load_target(db, workspace_id, user_id, actor)
    changes = body.model_dump(exclude_unset=True)
    if body.role is not None and body.role != member.role:
        if body.role in ("owner", "admin") and actor.role != "owner":
            raise forbidden("Only an owner can grant the owner or admin role")
        if member.role == "owner":
            await _ensure_not_last_owner(db, workspace_id)
        member.role = body.role
    if body.domain_role is not None:
        member.domain_role = body.domain_role
    if "member_monthly_cap_micro_usd" in changes:
        member.member_monthly_cap_micro_usd = body.member_monthly_cap_micro_usd
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="member.updated",
        target_type="user",
        target_id=user_id,
        payload=changes,
    )
    await db.commit()
    await hub.broadcast(workspace_id, "member_updated", {"user_id": str(user_id)})
    return member_out(member, target)


@router.delete("/workspaces/{workspace_id}/members/{user_id}", response_model=MemberRemoved)
async def remove_member(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    reassign_to: uuid.UUID | None = None,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> MemberRemoved:
    """Soft removal. Messages are never deleted: other branches may have forked from them.

    Team branches (and their open merge requests) move to `reassign_to`, or to the admin doing the
    removal. Private branches are archived and stay private.
    """
    leaving_self = user_id == user.id
    actor = await require_member(db, workspace_id, user.id, "viewer" if leaving_self else "admin")
    await db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    member, _ = await _load_target(db, workspace_id, user_id, actor)
    if member.role == "owner":
        await _ensure_not_last_owner(db, workspace_id)

    heir_id = reassign_to or user.id
    if heir_id == user_id:
        heir_id = await db.scalar(
            select(WorkspaceMember.user_id)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == "owner",
                WorkspaceMember.status == "active",
                WorkspaceMember.user_id != user_id,
            )
            .order_by(WorkspaceMember.joined_at)
            .limit(1)
        )
    heir = await require_member(db, workspace_id, heir_id) if heir_id else None
    if heir is None or not has_role(heir, "editor"):
        raise AppError(422, "INVALID_HEIR", "Branches must be reassigned to an active editor, admin or owner")

    member.status = "removed"
    await db.execute(
        update(Branch)
        .where(
            Branch.workspace_id == workspace_id,
            Branch.owner_id == user_id,
            Branch.visibility == "private",
            Branch.status != "merged",
        )
        .values(status="archived")
    )
    reassigned = await db.scalars(
        update(Branch)
        .where(Branch.workspace_id == workspace_id, Branch.owner_id == user_id, Branch.visibility == "team")
        .values(owner_id=heir.user_id)
        .returning(Branch.id)
    )
    reassigned_ids = list(reassigned)
    await db.execute(
        update(Branch)
        .where(Branch.workspace_id == workspace_id, Branch.assigned_to_user_id == user_id)
        .values(assigned_to_user_id=None)
    )
    await db.execute(
        delete(ApiKey).where(ApiKey.workspace_id == workspace_id, ApiKey.owner_user_id == user_id)
    )
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="member.removed",
        target_type="user",
        target_id=user_id,
        payload={"reassigned_to": str(heir.user_id), "branches": len(reassigned_ids)},
    )
    await db.commit()
    registry.stop_user(workspace_id, user_id)
    await hub.disconnect_user(workspace_id, user_id)
    await driver_left(workspace_id, user_id)
    await hub.broadcast(workspace_id, "member_updated", {"user_id": str(user_id)})
    return MemberRemoved(user_id=user_id, reassigned_branch_ids=reassigned_ids)


@router.get("/workspaces/{workspace_id}/audit", response_model=Page[AuditOut])
async def audit_log(
    workspace_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[AuditOut]:
    await require_member(db, workspace_id, user.id, "admin")
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = paginate(
        select(AuditEvent).where(AuditEvent.workspace_id == workspace_id), AuditEvent, cursor, limit
    )
    rows, next_cursor = split_page(list(await db.scalars(stmt)), limit)
    return Page(items=[AuditOut.model_validate(r) for r in rows], next_cursor=next_cursor)
