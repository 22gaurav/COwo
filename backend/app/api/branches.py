import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.collab_schemas import BranchOut, BranchPatch, ForkIn, MessageOut, ModelOut, SendMessage
from app.api.schemas import Page
from app.core.auth import current_user
from app.core.errors import AppError, forbidden
from app.core.idempotency import Idempotent, idempotency_key
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, decode_cursor, encode_cursor, paginate, split_page
from app.core.rbac import (
    can_see_branch,
    has_role,
    require_branch,
    require_member,
    require_writable,
    visible_branches,
)
from app.db.session import get_db
from app.models import AgentRun, Branch, Message, User
from app.models.runs import RUN_OPEN_STATUSES
from app.services.agent_runner.control import close_branch_runs
from app.services.agent_runner.runner import runs
from app.services.audit import record_audit
from app.services.chat import Turn, begin_turn, registry, relay, replay
from app.services.contracts import engine
from app.services.dag.ancestry import history_page
from app.services.dag.branches import ensure_branch_slot, fork_branch, is_main, lock_branch, main_branch
from app.services.llm_router.catalog import all_models, validate_choice
from app.services.realtime.hub import hub

router = APIRouter(tags=["branches"])


async def branch_out(db: AsyncSession, branch: Branch, user_id: uuid.UUID, main_version: int) -> BranchOut:
    parent_id = branch.parent_branch_id
    if parent_id is not None:
        parent = await db.get_one(Branch, parent_id)
        if not can_see_branch(parent, user_id):
            parent_id = None  # do not reveal that a private branch exists
    behind = (
        0
        if is_main(branch) or branch.status in ("merged", "archived")
        else main_version - branch.base_main_version
    )
    return BranchOut.model_validate(
        {
            **{f: getattr(branch, f) for f in BranchOut.model_fields if hasattr(Branch, f)},
            "is_main": is_main(branch),
            "parent_branch_id": parent_id,
            "behind_main_by": max(0, behind),
            "is_streaming": branch.id in registry.busy,
        }
    )


async def one_branch_out(db: AsyncSession, branch: Branch, user_id: uuid.UUID) -> BranchOut:
    main = await main_branch(db, branch.workspace_id)
    return await branch_out(db, branch, user_id, main.version)


def message_out(message: Message) -> MessageOut:
    return MessageOut.model_validate(
        {
            **{f: getattr(message, f) for f in MessageOut.model_fields if f != "metadata"},
            "metadata": message.meta,
        }
    )


@router.get("/models", response_model=list[ModelOut])
async def list_models(_: User = Depends(current_user)) -> list[ModelOut]:
    return [
        ModelOut(provider=m.provider, name=m.name, label=m.label, context_window=m.context_window)
        for m in all_models()
    ]


@router.get("/workspaces/{workspace_id}/branches", response_model=Page[BranchOut])
async def list_branches(
    workspace_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[BranchOut]:
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    main = await main_branch(db, workspace_id)
    stmt = select(Branch).where(Branch.workspace_id == workspace_id, visible_branches(user.id))
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, Branch, cursor, limit))), limit)
    items = [await branch_out(db, b, user.id, main.version) for b in rows]
    return Page(items=items, next_cursor=next_cursor)


@router.get("/branches/{branch_id}", response_model=BranchOut)
async def get_branch(
    branch_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> BranchOut:
    branch, _ = await require_branch(db, branch_id, user.id)
    return await one_branch_out(db, branch, user.id)


async def _check_assignee(
    db: AsyncSession, workspace_id: uuid.UUID, assignee: uuid.UUID, visibility: str
) -> None:
    member = await require_member(db, workspace_id, assignee)
    if not has_role(member, "editor"):
        raise AppError(422, "INVALID_ASSIGNEE", "Assign the branch to someone who can write in it")
    if visibility == "private":
        raise AppError(422, "INVALID_ASSIGNEE", "Share the branch with the team before assigning it")


@router.post(
    "/workspaces/{workspace_id}/branches/{parent_id}/fork", response_model=BranchOut, status_code=201
)
async def fork(
    workspace_id: uuid.UUID,
    parent_id: uuid.UUID,
    body: ForkIn,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    parent, member = await require_branch(db, parent_id, user.id, "editor")
    if parent.workspace_id != workspace_id:
        raise forbidden()
    idempotent = Idempotent(
        db, str(user.id), key, workspace_id, f"fork/{parent_id}", body.model_dump(mode="json")
    )
    if stored := await idempotent.claim():
        return stored[1]
    if body.model_provider or body.model_name:
        validate_choice(body.model_provider or "", body.model_name or "")
    if body.assigned_to_user_id and body.assigned_to_user_id != user.id:
        await _check_assignee(db, workspace_id, body.assigned_to_user_id, body.visibility)
    branch = await fork_branch(
        db,
        parent,
        actor_id=user.id,
        title=body.title,
        visibility=body.visibility,
        domain_role=body.domain_role or member.domain_role,
        owned_paths=body.owned_paths,
        from_message_id=body.from_message_id,
        model_provider=body.model_provider,
        model_name=body.model_name,
        assigned_to_user_id=body.assigned_to_user_id,
    )
    await db.refresh(branch)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="branch.forked",
        target_type="branch",
        target_id=branch.id,
        payload={"visibility": branch.visibility},
    )
    out = await one_branch_out(db, branch, user.id)
    await idempotent.complete(201, out.model_dump(mode="json"))
    await db.commit()
    await hub.branch_event(branch, "branch_created")
    return out


@router.patch("/branches/{branch_id}", response_model=BranchOut)
async def patch_branch(
    branch_id: uuid.UUID,
    body: BranchPatch,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> BranchOut:
    branch, member = await require_branch(db, branch_id, user.id, "editor")
    changes = body.model_dump(exclude_unset=True, exclude={"confirm_visibility_change"})
    is_admin, is_owner = has_role(member, "admin"), branch.owner_id == user.id
    if "branch_cap_micro_usd" in changes and not is_admin:
        raise forbidden("Only an admin can change a thread budget")
    if {"title", "status", "assigned_to_user_id", "domain_role", "owned_paths"} & changes.keys() and not (
        is_admin or is_owner
    ):
        raise forbidden("Only the branch owner or an admin can change this")
    if is_main(branch) and (
        {"title", "status", "visibility", "assigned_to_user_id", "domain_role", "owned_paths"}
        & changes.keys()
    ):
        raise AppError(
            409,
            "MAIN_IS_FIXED",
            "main cannot be renamed, assigned, archived, made private or given to a team",
        )
    if body.status == "active" and branch.status == "archived":
        await ensure_branch_slot(db, branch.workspace_id)  # locks the subscription before the branch

    branch = await lock_branch(db, branch_id)
    if not can_see_branch(branch, user.id):
        raise forbidden("This branch is private")
    if body.title is not None:
        branch.title = body.title
    if body.domain_role is not None:
        branch.domain_role = body.domain_role
    if body.owned_paths is not None:
        branch.owned_paths = body.owned_paths
    if body.model_provider is not None or body.model_name is not None:
        require_writable(branch)
        validate_choice(body.model_provider or "", body.model_name or "")
        branch.model_provider, branch.model_name = body.model_provider or "", body.model_name or ""
    if body.visibility is not None and body.visibility != branch.visibility:
        if branch.owner_id != user.id:
            raise forbidden("Only the branch owner can change who sees it")
        if body.visibility == "team" and not body.confirm_visibility_change:
            raise AppError(
                409,
                "VISIBILITY_CONFIRMATION_REQUIRED",
                "Sharing this branch shows its full history to the whole team. Confirm to continue.",
            )
        if body.visibility == "private" and (branch.status != "active" or branch.assigned_to_user_id):
            raise AppError(
                409, "BRANCH_IN_USE", "Close its merge request and unassign it before making it private"
            )
        if body.visibility == "private" and await db.scalar(
            select(AgentRun.id).where(
                AgentRun.branch_id == branch.id,
                AgentRun.status.in_(RUN_OPEN_STATUSES),
                AgentRun.current_driver_id != user.id,
            )
        ):
            raise AppError(409, "BRANCH_IN_USE", "A teammate is driving an agent run here")
        branch.visibility = body.visibility
    if "assigned_to_user_id" in changes:
        if body.assigned_to_user_id is not None:
            await _check_assignee(db, branch.workspace_id, body.assigned_to_user_id, branch.visibility)
        branch.assigned_to_user_id = body.assigned_to_user_id
    if "branch_cap_micro_usd" in changes:
        branch.branch_cap_micro_usd = body.branch_cap_micro_usd
    if body.status is not None and body.status != branch.status:
        if {body.status, branch.status} != {"active", "archived"}:
            raise AppError(409, "BRANCH_IN_USE", "Reject or merge the open merge request first")
        branch.status = body.status
    record_audit(
        db,
        workspace_id=branch.workspace_id,
        actor_id=user.id,
        action="branch.updated",
        target_type="branch",
        target_id=branch.id,
        payload={"fields": sorted(changes)},  # names only: a private title must not reach the audit log
    )
    await db.commit()
    runs.visibility_changed(branch)
    if body.status == "archived":
        await close_branch_runs(branch.id, "BRANCH_CLOSED")
    if {"status", "domain_role", "owned_paths"} & changes.keys():
        await engine.recheck(branch.id)
    if branch.assigned_to_user_id and "assigned_to_user_id" in changes:
        await hub.branch_event(
            branch, "branch_assigned", {"assigned_to_user_id": str(branch.assigned_to_user_id)}
        )
    if body.visibility == "private":
        # Teammates who had it open must drop it. The id is all they learn, and they knew it already.
        await hub.broadcast(branch.workspace_id, "branch_hidden", {"branch_id": str(branch.id)})
    await hub.branch_event(branch, "branch_updated")
    return await one_branch_out(db, branch, user.id)


@router.get("/branches/{branch_id}/messages", response_model=Page[MessageOut])
async def list_messages(
    branch_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[MessageOut]:
    """Oldest first within a page. `next_cursor` leads to older messages."""
    branch, _ = await require_branch(db, branch_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    before = decode_cursor(cursor)[1] if cursor else None
    messages, more = await history_page(db, branch, before, limit)
    next_cursor = encode_cursor(messages[0].created_at, messages[0].id) if more and messages else None
    return Page(items=[message_out(m) for m in messages], next_cursor=next_cursor)


@router.post("/branches/{branch_id}/messages/stream")
async def stream_message(
    branch_id: uuid.UUID,
    body: SendMessage,
    request: Request,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Server-Sent Events: `token`*, `usage`, then `done` or `error`."""
    branch, _ = await require_branch(db, branch_id, user.id, "editor")
    if bool(body.content) == bool(body.retry_message_id):
        raise AppError(422, "EMPTY_MESSAGE", "Write a message first")
    await db.close()  # do not hold a connection while the reply streams
    result = await begin_turn(
        branch=branch, user=user, content=body.content, retry_message_id=body.retry_message_id, key=key
    )
    events = relay(result, request.is_disconnected) if isinstance(result, Turn) else replay(result)
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
