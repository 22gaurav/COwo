import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.ids import uuid7
from app.models import Branch, User, Workspace, WorkspaceMember
from app.services.audit import record_audit
from app.services.billing.provider import get_billing_provider, lock_subscription


async def create_workspace(db: AsyncSession, owner: User, name: str, domain: str = "general") -> Workspace:
    """Workspace, main branch, owner membership and subscription in one transaction (caller commits)."""
    # Serialise per user so parallel requests cannot exceed the workspace limit.
    await db.execute(select(User.id).where(User.id == owner.id).with_for_update())
    owned = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(
            WorkspaceMember.user_id == owner.id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.status == "active",
        )
    )
    limit = get_settings().max_workspaces_per_user
    if (owned or 0) >= limit:
        raise AppError(409, "WORKSPACE_LIMIT_REACHED", f"You can own at most {limit} workspaces")

    workspace = Workspace(id=uuid7(), name=name)
    db.add(workspace)
    await db.flush()
    main = Branch(
        id=uuid7(),
        workspace_id=workspace.id,
        title="main",
        owner_id=owner.id,
        visibility="team",
        model_provider=workspace.default_provider,
        model_name=workspace.default_model,
    )
    db.add(main)
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=owner.id, role="owner", domain_role=domain))
    await get_billing_provider().create_subscription(db, workspace.id, owner.id)
    await db.flush()
    workspace.main_branch_id = main.id
    record_audit(
        db,
        workspace_id=workspace.id,
        actor_id=owner.id,
        action="workspace.created",
        target_type="workspace",
        target_id=workspace.id,
    )
    await db.flush()
    return workspace


async def add_member(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    email: str,
    display_name: str | None,
    role: str,
    domain_role: str = "general",
) -> WorkspaceMember:
    """Adds or re-activates a member. The subscription lock makes the seat limit race-free."""
    sub = await lock_subscription(db, workspace_id)
    email = email.strip().lower()
    user = await db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, display_name=display_name or email.split("@")[0])
        db.add(user)
        await db.flush()
    member = await db.scalar(
        select(WorkspaceMember)
        .where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user.id)
        .with_for_update()
    )
    if member and member.status == "active":
        raise AppError(409, "ALREADY_MEMBER", "That person is already a member")
    seats = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.status == "active")
    )
    if (seats or 0) >= sub.max_seats:
        raise AppError(409, "SEAT_LIMIT_REACHED", f"This plan has {sub.max_seats} seats")
    if member:
        member.status, member.role, member.domain_role = "active", role, domain_role
    else:
        member = WorkspaceMember(
            workspace_id=workspace_id, user_id=user.id, role=role, domain_role=domain_role
        )
        db.add(member)
    await db.flush()
    return member
