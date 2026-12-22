import hmac
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header
from pydantic import Field, SecretStr
from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import BillingMode, In, Out
from app.core.auth import current_user
from app.core.config import get_settings
from app.core.errors import AppError, forbidden, not_found
from app.core.idempotency import Idempotent, idempotency_key
from app.core.ids import uuid7
from app.core.rbac import can_see_branch, get_workspace, has_role, require_member
from app.core.vault import seal, unseal
from app.db.session import get_db
from app.models import ApiKey, Branch, Message, User, WorkspaceMember, WorkspaceSubscription
from app.services.audit import record_audit
from app.services.billing.provider import get_billing_provider
from app.services.llm_router.catalog import default_model
from app.services.llm_router.router import PROVIDERS, Candidate, user_facing
from app.services.llm_router.types import ProviderError
from app.services.realtime.hub import hub

router = APIRouter(tags=["billing"])
MAX_BRANCH_ROWS = 100


class MemberBurn(Out):
    user_id: uuid.UUID
    display_name: str
    used_micro_usd: int
    reserved_micro_usd: int
    cap_micro_usd: int | None
    byok_estimated_micro_usd: int


class BranchBurn(Out):
    branch_id: uuid.UUID
    title: str | None  # None: someone else's private branch
    used_micro_usd: int
    reserved_micro_usd: int
    cap_micro_usd: int | None
    byok_estimated_micro_usd: int


class BillingOut(Out):
    billing_mode: BillingMode
    fallback_to_byok: bool
    allow_downgrade_on_low_credits: bool
    platform_inference: Literal["mock", "free_chain"]
    plan_code: str
    status: str
    period_start: datetime
    period_end: datetime
    max_seats: int
    max_active_branches: int
    pool_micro_usd: int
    used_micro_usd: int
    reserved_micro_usd: int
    remaining_micro_usd: int
    by_member: list[MemberBurn]
    by_branch: list[BranchBurn]


class ModePatch(In):
    billing_mode: BillingMode | None = None
    fallback_to_byok: bool | None = None
    allow_downgrade_on_low_credits: bool | None = None


class GrantIn(In):
    amount_micro_usd: Annotated[int, Field(gt=0, le=10**12)]
    # grant/topup add to the pool. reset starts a new period with exactly this pool.
    mode: Literal["grant", "topup", "reset"] = "topup"
    note: Annotated[str, Field(max_length=200)] = ""


class GrantOut(Out):
    workspace_id: uuid.UUID
    pool_micro_usd: int
    used_micro_usd: int
    reserved_micro_usd: int
    remaining_micro_usd: int


class KeyIn(In):
    scope: Literal["workspace", "user"]
    provider: Literal["openai", "anthropic", "gemini"]
    api_key: Annotated[SecretStr, Field(min_length=16, max_length=400)]


class KeyOut(Out):
    id: uuid.UUID
    scope: Literal["workspace", "user"]
    provider: Literal["openai", "anthropic", "gemini"]
    last4: str
    is_active: bool
    last_verified_at: datetime | None
    created_at: datetime


async def _subscription(db: AsyncSession, workspace_id: uuid.UUID) -> WorkspaceSubscription:
    sub = await db.scalar(
        select(WorkspaceSubscription).where(WorkspaceSubscription.workspace_id == workspace_id)
    )
    if sub is None:
        raise not_found("Workspace subscription")
    return sub


async def _byok_estimates(
    db: AsyncSession, workspace_id: uuid.UUID, since: datetime, group: Any
) -> dict[str, int]:
    rows = await db.execute(
        select(group, func.sum(cast(Message.meta["cost_micro_usd"].astext, BigInteger)))
        .where(
            Message.workspace_id == workspace_id,
            Message.created_at >= since,
            Message.role == "assistant",
            Message.meta["billing_mode_used"].astext.in_(("workspace_byok", "user_byok")),
        )
        .group_by(group)
    )
    return {str(key): int(total or 0) for key, total in rows}


async def _billing(db: AsyncSession, workspace_id: uuid.UUID, me: WorkspaceMember) -> BillingOut:
    workspace = await get_workspace(db, workspace_id)
    sub = await _subscription(db, workspace_id)
    is_admin = has_role(me, "admin")
    member_estimates = await _byok_estimates(
        db, workspace_id, sub.period_start, Message.meta["requested_by"].astext
    )
    branch_estimates = await _byok_estimates(db, workspace_id, sub.period_start, Message.branch_id)
    members = await db.execute(
        select(WorkspaceMember, User)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
        .order_by(WorkspaceMember.member_period_used_micro_usd.desc(), WorkspaceMember.joined_at)
    )
    branches = await db.scalars(
        select(Branch)
        .where(Branch.workspace_id == workspace_id)
        .order_by(Branch.branch_used_micro_usd.desc(), Branch.created_at)
        .limit(MAX_BRANCH_ROWS)
    )
    return BillingOut(
        billing_mode=workspace.billing_mode,  # type: ignore[arg-type]
        fallback_to_byok=workspace.fallback_to_byok,
        allow_downgrade_on_low_credits=workspace.allow_downgrade_on_low_credits,
        platform_inference=get_settings().llm_provider,
        plan_code=sub.plan_code,
        status=sub.status,
        period_start=sub.period_start,
        period_end=sub.period_end,
        max_seats=sub.max_seats,
        max_active_branches=sub.max_active_branches,
        pool_micro_usd=sub.pool_micro_usd,
        used_micro_usd=sub.used_micro_usd,
        reserved_micro_usd=sub.reserved_micro_usd,
        remaining_micro_usd=sub.pool_micro_usd - sub.used_micro_usd - sub.reserved_micro_usd,
        by_member=[
            MemberBurn(
                user_id=user.id,
                display_name=user.display_name,
                used_micro_usd=m.member_period_used_micro_usd,
                reserved_micro_usd=m.member_period_reserved_micro_usd,
                cap_micro_usd=m.member_monthly_cap_micro_usd,
                byok_estimated_micro_usd=member_estimates.get(str(user.id), 0),
            )
            for m, user in members
            if (is_admin or user.id == me.user_id)
            and (m.status == "active" or m.member_period_used_micro_usd)
        ],
        by_branch=[
            BranchBurn(
                branch_id=b.id,
                title=b.title if can_see_branch(b, me.user_id) else None,
                used_micro_usd=b.branch_used_micro_usd,
                reserved_micro_usd=b.branch_reserved_micro_usd,
                cap_micro_usd=b.branch_cap_micro_usd,
                byok_estimated_micro_usd=branch_estimates.get(str(b.id), 0),
            )
            for b in branches
            if can_see_branch(b, me.user_id) or (is_admin and b.branch_used_micro_usd)
        ],
    )


@router.get("/workspaces/{workspace_id}/billing", response_model=BillingOut)
async def get_billing(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> BillingOut:
    """Admins see everyone. Other members see the pool, their own usage and the branches they can open."""
    return await _billing(db, workspace_id, await require_member(db, workspace_id, user.id))


@router.patch("/workspaces/{workspace_id}/billing/mode", response_model=BillingOut)
async def patch_mode(
    workspace_id: uuid.UUID,
    body: ModePatch,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> BillingOut:
    me = await require_member(db, workspace_id, user.id, "admin")
    workspace = await get_workspace(db, workspace_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    for name, value in changes.items():
        setattr(workspace, name, value)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="billing.mode_changed",
        target_type="workspace",
        target_id=workspace_id,
        payload=changes,
    )
    await db.commit()
    await hub.broadcast(workspace_id, "billing_updated", {})
    return await _billing(db, workspace_id, me)


async def require_admin_secret(x_admin_secret: str | None = Header(default=None)) -> None:
    expected = get_settings().admin_api_secret.get_secret_value()
    if not expected:
        raise AppError(503, "ADMIN_API_DISABLED", "Set ADMIN_API_SECRET on the server to use this endpoint")
    if not hmac.compare_digest((x_admin_secret or "").encode(), expected.encode()):
        raise forbidden("Invalid admin secret")


@router.post(
    "/admin/workspaces/{workspace_id}/grant-credits",
    response_model=GrantOut,
    dependencies=[Depends(require_admin_secret)],
)
async def grant_credits(
    workspace_id: uuid.UUID,
    body: GrantIn,
    key: str = Depends(idempotency_key),
    db: AsyncSession = Depends(get_db),
) -> Any:
    await get_workspace(db, workspace_id)
    idempotent = Idempotent(db, "admin", key, workspace_id, f"grant/{workspace_id}", body.model_dump())
    if stored := await idempotent.claim():
        return stored[1]
    sub = await get_billing_provider().add_credits(
        db, workspace_id, body.amount_micro_usd, kind=body.mode, idempotency_key=key, note=body.note
    )
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=None,
        action=f"credits.{body.mode}",
        target_type="workspace",
        target_id=workspace_id,
        payload={"amount_micro_usd": body.amount_micro_usd},
    )
    out = GrantOut(
        workspace_id=workspace_id,
        pool_micro_usd=sub.pool_micro_usd,
        used_micro_usd=sub.used_micro_usd,
        reserved_micro_usd=sub.reserved_micro_usd,
        remaining_micro_usd=sub.pool_micro_usd - sub.used_micro_usd - sub.reserved_micro_usd,
    )
    await idempotent.complete(200, out.model_dump(mode="json"))
    await db.commit()
    await hub.broadcast(workspace_id, "billing_updated", {})
    return out


# --- BYOK keys -----------------------------------------------------------------------------------


async def _own_key(db: AsyncSession, workspace_id: uuid.UUID, key_id: uuid.UUID, user: User) -> ApiKey:
    member = await require_member(db, workspace_id, user.id)
    row = await db.get(ApiKey, key_id)
    if (
        row is None
        or row.workspace_id != workspace_id
        or (row.scope == "user" and row.owner_user_id != user.id)
    ):
        raise not_found("API key")
    if row.scope == "workspace" and not has_role(member, "admin"):
        raise forbidden("Only an admin can manage the shared key")
    return row


@router.post("/workspaces/{workspace_id}/keys", response_model=KeyOut, status_code=201)
async def add_key(
    workspace_id: uuid.UUID,
    body: KeyIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> ApiKey:
    """Stores a key encrypted, replacing any earlier key for the same provider and owner."""
    member = await require_member(
        db, workspace_id, user.id, "admin" if body.scope == "workspace" else "editor"
    )
    secret = body.api_key.get_secret_value().strip()
    if len(secret) < 16 or not secret.isascii() or not secret.isprintable() or " " in secret:
        raise AppError(422, "INVALID_KEY_FORMAT", "That does not look like an API key")
    owner_id = None if body.scope == "workspace" else member.user_id
    # The member row lock keeps two quick saves from both inserting an active key.
    await db.execute(select(WorkspaceMember.id).where(WorkspaceMember.id == member.id).with_for_update())
    await _delete_keys(db, workspace_id, owner_id, body.provider)
    row = ApiKey(
        id=uuid7(),
        workspace_id=workspace_id,
        owner_user_id=owner_id,
        scope=body.scope,
        provider=body.provider,
        last4=secret[-4:],
    )
    seal(row, secret)
    db.add(row)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="key.added",
        target_type="key",
        target_id=row.id,
        payload={"provider": body.provider, "scope": body.scope},
    )
    await db.commit()
    await db.refresh(row)
    await hub.broadcast(workspace_id, "billing_updated", {})
    return row


async def _delete_keys(
    db: AsyncSession, workspace_id: uuid.UUID, owner_id: uuid.UUID | None, provider: str
) -> None:
    rows = await db.scalars(
        select(ApiKey).where(
            ApiKey.workspace_id == workspace_id,
            ApiKey.provider == provider,
            ApiKey.owner_user_id.is_(None) if owner_id is None else ApiKey.owner_user_id == owner_id,
        )
    )
    for row in rows:
        await db.delete(row)
    await db.flush()


@router.get("/workspaces/{workspace_id}/keys", response_model=list[KeyOut])
async def list_keys(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> list[ApiKey]:
    """The shared keys and your own. Never a key's value, never a teammate's personal key."""
    await require_member(db, workspace_id, user.id)
    rows = await db.scalars(
        select(ApiKey)
        .where(
            ApiKey.workspace_id == workspace_id,
            (ApiKey.scope == "workspace") | (ApiKey.owner_user_id == user.id),
        )
        .order_by(ApiKey.created_at)
    )
    return list(rows)


@router.delete("/workspaces/{workspace_id}/keys/{key_id}", status_code=200)
async def delete_key(
    workspace_id: uuid.UUID,
    key_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    row = await _own_key(db, workspace_id, key_id, user)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="key.deleted",
        target_type="key",
        target_id=row.id,
        payload={"provider": row.provider, "scope": row.scope},
    )
    await db.delete(row)
    await db.commit()
    await hub.broadcast(workspace_id, "billing_updated", {})
    return {"deleted": True}


@router.post("/workspaces/{workspace_id}/keys/{key_id}/verify", response_model=KeyOut)
async def verify_key(
    workspace_id: uuid.UUID,
    key_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> ApiKey:
    """Asks the provider to list its models, which costs nothing."""
    row = await _own_key(db, workspace_id, key_id, user)
    secret = await unseal(db, row)
    try:
        await PROVIDERS[row.provider].verify_key(secret)
    except ProviderError as error:
        shown = user_facing(error, Candidate(default_model(row.provider), key_scope=str(row.id)))
        # 401 would tell the browser that its own session ended.
        raise AppError(422 if error.status == 401 else 502, shown.code, shown.message) from None
    row.last_verified_at = datetime.now().astimezone()
    await db.commit()
    return row
