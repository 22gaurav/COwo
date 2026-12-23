import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.branches import message_out, one_branch_out
from app.api.collab_schemas import BranchOut, MessageOut
from app.api.schemas import In, Out, Page
from app.core.auth import current_user
from app.core.errors import AppError, forbidden, not_found
from app.core.idempotency import Idempotent, idempotency_key
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, paginate, split_page
from app.core.rbac import (
    get_workspace,
    has_role,
    require_branch,
    require_member,
    require_writable,
    visible_branches,
)
from app.db.session import get_db
from app.models import Branch, Decision, MergeRequest, User, WorkspaceMember
from app.models.collab import MR_OPEN_STATUSES
from app.services.agent_runner.control import close_branch_runs
from app.services.audit import record_audit
from app.services.chat import registry
from app.services.contracts import engine
from app.services.dag.ancestry import branch_delta
from app.services.dag.branches import is_main, lock_branch, main_branch
from app.services.merge import commit
from app.services.merge.analysis import ANALYZE_JOB, conversation
from app.services.merge.gate import CHECKED
from app.services.realtime.hub import hub
from app.workers.queue import JobQueue, get_job_queue

router = APIRouter(tags=["merges"])
Mode = Literal["squash", "cherry_pick"]


class OpenMR(In):
    mode: Mode = "squash"
    selected_msg_ids: list[uuid.UUID] = []
    # Opening a merge request on a private branch shares it with the team.
    confirm_visibility_change: bool = False


class RecheckIn(In):
    mode: Mode | None = None
    selected_msg_ids: list[uuid.UUID] | None = None


class ResolutionIn(In):
    decision_id: uuid.UUID
    action: Literal["supersede", "keep_existing"]


class ApproveIn(In):
    resolutions: list[ResolutionIn] = []
    acknowledge_manual_review: bool = False
    manual_summary: Annotated[str, StringConstraints(strip_whitespace=True, max_length=10_000)] | None = None


class MergeRequestOut(Out):
    id: uuid.UUID
    workspace_id: uuid.UUID
    source_branch_id: uuid.UUID
    target_branch_id: uuid.UUID
    target_base_ver: int
    mode: Mode
    selected_msg_ids: list[uuid.UUID]
    squash_summary: dict[str, Any] | None
    conflict_report: dict[str, Any] | None
    proposed_contract_changes: list[dict[str, Any]]
    status: Literal["analyzing", "ready", "conflicted", "blocked_by_drift", "merged", "rejected", "reverted"]
    merged_version: int | None
    reverted_version: int | None
    author_id: uuid.UUID
    reviewer_id: uuid.UUID | None
    created_at: datetime
    merged_at: datetime | None


class MergeRequestDetail(MergeRequestOut):
    source_title: str
    can_approve: bool
    is_stale: bool
    delta: list[MessageOut]


class RevertOut(Out):
    merge_request: MergeRequestOut
    how: Literal["pointer_restored", "compensating_commit"]


class DecisionOut(Out):
    id: uuid.UUID
    source_branch_id: uuid.UUID | None
    source_message_id: uuid.UUID | None
    merge_request_id: uuid.UUID | None
    topic_key: str
    statement: str
    status: Literal["active", "superseded"]
    superseded_by_id: uuid.UUID | None
    created_at: datetime


class DecisionPatch(In):
    status: Literal["superseded"]
    superseded_by_id: uuid.UUID | None = None


class SyncOut(Out):
    branch: BranchOut
    message: MessageOut | None


async def _can_approve(db: AsyncSession, member: WorkspaceMember) -> bool:
    if has_role(member, "admin"):
        return True
    workspace = await get_workspace(db, member.workspace_id)
    return workspace.allow_editor_merge_approve and has_role(member, "editor")


async def _load(
    db: AsyncSession, mr_id: uuid.UUID, user: User, minimum: str = "viewer"
) -> tuple[MergeRequest, Branch, WorkspaceMember]:
    mr = await db.get(MergeRequest, mr_id)
    if mr is None:
        raise not_found("Merge request")
    source, member = await require_branch(db, mr.source_branch_id, user.id, minimum)
    return mr, source, member


async def _require_approver(db: AsyncSession, member: WorkspaceMember) -> None:
    if not await _can_approve(db, member):
        raise forbidden("Only an owner or admin can approve or revert merges in this workspace")


async def _check_selection(db: AsyncSession, source: Branch, mode: Mode, selected: list[uuid.UUID]) -> None:
    available = {m.id for m in conversation(await branch_delta(db, source))}
    if not available:
        raise AppError(422, "NOTHING_TO_MERGE", "This branch has no messages of its own yet")
    if mode == "cherry_pick" and (not selected or not set(selected) <= available):
        raise AppError(422, "INVALID_SELECTION", "Select one or more messages from this branch")


@router.post("/branches/{branch_id}/merge-requests", response_model=MergeRequestOut, status_code=201)
async def open_merge_request(
    branch_id: uuid.UUID,
    body: OpenMR,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    queue: JobQueue = Depends(get_job_queue),
) -> MergeRequest:
    """Proposes a branch for main. Extraction and the conflict check run in the background."""
    branch, member = await require_branch(db, branch_id, user.id, "editor")
    if is_main(branch):
        raise AppError(409, "MAIN_IS_FIXED", "main cannot be merged into itself")
    if user.id not in (branch.owner_id, branch.assigned_to_user_id) and not has_role(member, "admin"):
        raise forbidden("Only the branch owner, its assignee or an admin can open a merge request")
    source = await lock_branch(db, branch_id)
    require_writable(source)
    if source.id in registry.busy:
        raise AppError(409, "BRANCH_BUSY", "Wait for the current reply to finish")
    if source.visibility == "private":
        if not body.confirm_visibility_change:
            raise AppError(
                409,
                "VISIBILITY_CONFIRMATION_REQUIRED",
                "Opening a merge request shares this private branch with your team. Confirm to continue.",
            )
        source.visibility = "team"
    open_mr = await db.scalar(
        select(MergeRequest.id).where(
            MergeRequest.source_branch_id == source.id, MergeRequest.status.in_(MR_OPEN_STATUSES)
        )
    )
    if open_mr:
        raise AppError(
            409,
            "ALREADY_OPEN",
            "This branch already has an open merge request",
            {"merge_request_id": str(open_mr)},
        )
    await _check_selection(db, source, body.mode, body.selected_msg_ids)
    main = await main_branch(db, source.workspace_id)
    mr = MergeRequest(
        workspace_id=source.workspace_id,
        source_branch_id=source.id,
        target_branch_id=main.id,
        target_base_ver=main.version,
        mode=body.mode,
        selected_msg_ids=body.selected_msg_ids if body.mode == "cherry_pick" else [],
        status="analyzing",
        author_id=user.id,
    )
    db.add(mr)
    source.status = "open_pr"
    await db.flush()
    record_audit(
        db,
        workspace_id=mr.workspace_id,
        actor_id=user.id,
        action="merge_request.opened",
        target_type="merge_request",
        target_id=mr.id,
        payload={"mode": mr.mode, "source_branch_id": str(source.id)},
    )
    await db.commit()
    await db.refresh(mr)
    queue.enqueue(ANALYZE_JOB, merge_request_id=str(mr.id), payer_id=str(user.id))
    await hub.branch_event(source, "pr_opened", {"merge_request_id": str(mr.id)})
    return mr


@router.get("/workspaces/{workspace_id}/merge-requests", response_model=Page[MergeRequestOut])
async def list_merge_requests(
    workspace_id: uuid.UUID,
    branch_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[MergeRequestOut]:
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = (
        select(MergeRequest)
        .join(Branch, Branch.id == MergeRequest.source_branch_id)
        .where(MergeRequest.workspace_id == workspace_id, visible_branches(user.id))
    )
    if branch_id:
        stmt = stmt.where(MergeRequest.source_branch_id == branch_id)
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, MergeRequest, cursor, limit))), limit)
    return Page(items=[MergeRequestOut.model_validate(r) for r in rows], next_cursor=next_cursor)


@router.get("/merge-requests/{mr_id}", response_model=MergeRequestDetail)
async def get_merge_request(
    mr_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> MergeRequestDetail:
    mr, source, member = await _load(db, mr_id, user)
    main = await main_branch(db, mr.workspace_id)
    head = (mr.conflict_report or {}).get("source_head_id")
    stale = mr.status in CHECKED and (
        main.version != mr.target_base_ver or (head is not None and head != str(source.head_message_id))
    )
    return MergeRequestDetail(
        **MergeRequestOut.model_validate(mr).model_dump(),
        source_title=source.title,
        can_approve=await _can_approve(db, member),
        is_stale=stale,
        delta=[message_out(m) for m in conversation(await branch_delta(db, source))],
    )


async def _contracts_moved(workspace_id: uuid.UUID, keys: list[str]) -> None:
    """main's contracts changed: tell everyone, and check the branches that rely on them right away."""
    if keys:
        await hub.broadcast(workspace_id, "contract_updated", {"contract_keys": keys})
        await engine.recheck_dependents(workspace_id, keys)


@router.post("/merge-requests/{mr_id}/approve", response_model=MergeRequestOut)
async def approve_merge_request(
    mr_id: uuid.UUID,
    body: ApproveIn,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """200 for one approver; 409 STALE_TARGET_VERSION for everyone who checked against an older main."""
    mr, _, member = await _load(db, mr_id, user)
    await _require_approver(db, member)
    idempotent = Idempotent(
        db, str(user.id), key, mr.workspace_id, f"approve/{mr_id}", body.model_dump(mode="json")
    )
    if stored := await idempotent.claim():
        return stored[1]
    # First on its own, so that a new alert is stored and announced even though the merge is refused.
    result = await engine.recheck(mr.source_branch_id)
    if result.blockers and mr.status in CHECKED:
        raise commit.blocked_by_drift(result.blockers)
    if registry.busy.get(mr.source_branch_id) == "agent":
        raise AppError(409, "BRANCH_BUSY", "An agent is still working in this branch. Pause it first.")
    mr, target, source = await commit.approve(
        db,
        mr_id,
        reviewer_id=user.id,
        resolutions=[commit.Resolution(r.decision_id, r.action) for r in body.resolutions],
        acknowledge_manual_review=body.acknowledge_manual_review,
        manual_summary=body.manual_summary or None,
    )
    out = MergeRequestOut.model_validate(mr)
    await idempotent.complete(200, out.model_dump(mode="json"))
    await db.commit()
    await hub.branch_event(
        target, "main_updated", {"version": target.version, "merge_request_id": str(mr.id)}
    )
    await hub.branch_event(source, "branch_updated")
    await close_branch_runs(source.id, "BRANCH_CLOSED")
    await engine.recheck(source.id)
    await _contracts_moved(mr.workspace_id, [c["contract_key"] for c in mr.proposed_contract_changes])
    return out


@router.post("/merge-requests/{mr_id}/reject", response_model=MergeRequestOut)
async def reject_merge_request(
    mr_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> MergeRequest:
    mr, source, member = await _load(db, mr_id, user, "editor")
    if user.id not in (mr.author_id, source.owner_id) and not await _can_approve(db, member):
        raise forbidden("Only the author, the branch owner or an approver can close this")
    await lock_branch(db, mr.target_branch_id)
    mr = await commit.lock_merge_request(db, mr_id)
    if mr.status not in MR_OPEN_STATUSES:
        raise AppError(409, "NOT_OPEN", f"This merge request is {mr.status}")
    source = await lock_branch(db, mr.source_branch_id)
    mr.status, mr.reviewer_id, source.status = "rejected", user.id, "active"
    record_audit(
        db,
        workspace_id=mr.workspace_id,
        actor_id=user.id,
        action="merge_request.rejected",
        target_type="merge_request",
        target_id=mr.id,
    )
    await db.commit()
    await hub.branch_event(source, "branch_updated", {"merge_request_id": str(mr.id)})
    return mr


@router.post("/merge-requests/{mr_id}/recheck", response_model=MergeRequestOut)
async def recheck_merge_request(
    mr_id: uuid.UUID,
    body: RecheckIn | None = None,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    queue: JobQueue = Depends(get_job_queue),
) -> MergeRequest:
    """Runs extraction and the conflict check again, against main as it is now."""
    body = body or RecheckIn()
    _, source, _ = await _load(db, mr_id, user, "editor")
    mr = await commit.lock_merge_request(db, mr_id)
    if mr.status not in CHECKED:
        raise AppError(409, "NOT_CHECKABLE", f"This merge request is {mr.status}")
    if source.id in registry.busy:
        raise AppError(409, "BRANCH_BUSY", "Wait for the current reply to finish")
    mode: Mode = body.mode or mr.mode  # type: ignore[assignment]
    selected = mr.selected_msg_ids if body.selected_msg_ids is None else body.selected_msg_ids
    await _check_selection(db, source, mode, selected)
    mr.mode, mr.selected_msg_ids = mode, selected if mode == "cherry_pick" else []
    mr.status = "analyzing"
    await db.commit()
    queue.enqueue(ANALYZE_JOB, merge_request_id=str(mr.id), payer_id=str(user.id))
    await hub.branch_event(source, "branch_updated", {"merge_request_id": str(mr.id)})
    return mr


@router.post("/merge-requests/{mr_id}/revert", response_model=RevertOut)
async def revert_merge_request(
    mr_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> RevertOut:
    _, _, member = await _load(db, mr_id, user)
    await _require_approver(db, member)
    mr, target, source, how, contract_keys = await commit.revert(db, mr_id, actor_id=user.id)
    await db.commit()
    await hub.branch_event(
        target, "main_updated", {"version": target.version, "merge_request_id": str(mr.id)}
    )
    await hub.branch_event(source, "branch_updated")
    await engine.recheck(source.id)
    await _contracts_moved(mr.workspace_id, contract_keys)
    return RevertOut(merge_request=MergeRequestOut.model_validate(mr), how=how)  # type: ignore[arg-type]


@router.post("/branches/{branch_id}/rebase", response_model=SyncOut)
async def rebase_branch(
    branch_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> SyncOut:
    branch, _ = await require_branch(db, branch_id, user.id, "editor")
    require_writable(branch)
    registry.acquire(branch_id)  # a reply in progress would end up on the wrong side of the update
    try:
        branch, message = await commit.sync_branch(db, branch_id, actor_id=user.id)
        await db.commit()
    finally:
        registry.release(branch_id)
    if message:
        await db.refresh(message)
        await hub.branch_event(branch, "branch_updated")
    return SyncOut(
        branch=await one_branch_out(db, branch, user.id), message=message_out(message) if message else None
    )


@router.get("/workspaces/{workspace_id}/decisions", response_model=Page[DecisionOut])
async def list_decisions(
    workspace_id: uuid.UUID,
    status: Literal["active", "superseded"] | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[DecisionOut]:
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = select(Decision).where(Decision.workspace_id == workspace_id)
    if status:
        stmt = stmt.where(Decision.status == status)
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, Decision, cursor, limit))), limit)
    return Page(items=[DecisionOut.model_validate(r) for r in rows], next_cursor=next_cursor)


@router.patch("/decisions/{decision_id}", response_model=DecisionOut)
async def supersede_decision(
    decision_id: uuid.UUID,
    body: DecisionPatch,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Decision:
    decision = await db.get(Decision, decision_id, with_for_update=True)
    if decision is None:
        raise not_found("Decision")
    await _require_approver(db, await require_member(db, decision.workspace_id, user.id))
    if decision.status != "active":
        raise AppError(409, "ALREADY_SUPERSEDED", "This decision has already been replaced")
    if body.superseded_by_id:
        other = await db.get(Decision, body.superseded_by_id)
        if other is None or other.workspace_id != decision.workspace_id or other.id == decision.id:
            raise AppError(422, "INVALID_REPLACEMENT", "Choose another decision from this workspace")
    decision.status, decision.superseded_by_id = "superseded", body.superseded_by_id
    record_audit(
        db,
        workspace_id=decision.workspace_id,
        actor_id=user.id,
        action="decision.superseded",
        target_type="decision",
        target_id=decision.id,
    )
    await db.commit()
    await hub.broadcast(decision.workspace_id, "decisions_updated", {"decision_id": str(decision.id)})
    return decision
