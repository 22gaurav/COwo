"""Live agent runs. Everyone who can see the branch can watch; editors can pause, steer and take over."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import DomainRole, In, Out, Page
from app.core.auth import current_user
from app.core.errors import not_found
from app.core.idempotency import Idempotent, idempotency_key
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, paginate, split_page
from app.core.rbac import require_branch, require_member, visible_branches
from app.db.session import get_db, session_scope
from app.models import AgentRun, Branch, DriftAlert, RunStep, SteerMessage, User
from app.models.runs import RUN_OPEN_STATUSES
from app.services.agent_runner import control
from app.services.agent_runner.control import Actor
from app.services.agent_runner.runner import runs

router = APIRouter(tags=["runs"])
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
RunStatus = Literal[
    "queued",
    "running",
    "paused",
    "awaiting_handoff",
    "awaiting_approval",
    "completed",
    "failed",
    "canceled",
]


class StartRun(In):
    goal: Text
    max_steps: Annotated[int, Field(ge=3, le=50)] = 12


class SteerIn(In):
    content: Text


class HandoffIn(In):
    expected_state_version: int
    target_user_id: uuid.UUID | None = None
    target_domain: DomainRole | None = None
    note: Reason = ""

    @model_validator(mode="after")
    def _one_target(self) -> "HandoffIn":
        if (self.target_user_id is None) == (self.target_domain is None):
            raise ValueError("Name one teammate or one team")
        return self


class ClaimIn(In):
    expected_state_version: int


class ApproveStepIn(In):
    expected_state_version: int
    # recheck: the cause is gone. accept_contract: move main to the new version. override: let it through.
    decision: Literal["recheck", "accept_contract", "override"] = "recheck"
    reason: Reason = ""


class RunOut(Out):
    id: uuid.UUID
    workspace_id: uuid.UUID
    branch_id: uuid.UUID
    goal: str
    status: RunStatus
    current_driver_id: uuid.UUID
    handoff_target_user_id: uuid.UUID | None
    handoff_target_domain: DomainRole | None
    handoff_note: str | None
    current_step_index: int
    max_steps: int
    pending_approval_payload: dict[str, Any] | None
    state_version: int
    error_reason: str | None
    created_at: datetime
    updated_at: datetime


class RunListItem(RunOut):
    branch_title: str
    domain_role: DomainRole
    open_alerts: int
    current_step_type: str | None


class StepOut(Out):
    id: uuid.UUID
    step_index: int
    step_type: str
    status: Literal["running", "completed", "failed", "canceled"]
    actor_driver_id: uuid.UUID
    input_summary: dict[str, Any]
    output_content: str
    proposed_contracts: list[dict[str, Any]] | None
    token_usage: dict[str, Any]
    started_at: datetime
    completed_at: datetime | None


class SteerOut(Out):
    id: uuid.UUID
    author_id: uuid.UUID
    seq: int
    content: str
    consumed_at_step_index: int | None
    created_at: datetime


class RunDetail(RunOut):
    steps: list[StepOut]
    steers: list[SteerOut]


async def _load(
    db: AsyncSession, run_id: uuid.UUID, user: User, minimum: str = "viewer"
) -> tuple[AgentRun, Branch, Actor]:
    run = await db.get(AgentRun, run_id)
    if run is None:
        raise not_found("Run")
    branch, member = await require_branch(db, run.branch_id, user.id, minimum)
    return run, branch, Actor(user, member)


async def _detail(run_id: uuid.UUID) -> RunDetail:
    async with session_scope() as db:  # a fresh session: background steps have moved on since
        run = await db.get_one(AgentRun, run_id)
        steps = await db.scalars(select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.step_index))
        steers = await db.scalars(
            select(SteerMessage).where(SteerMessage.run_id == run_id).order_by(SteerMessage.seq)
        )
        out = []
        for step in steps:
            item = StepOut.model_validate(step)
            if step.status == "running" and (live := runs.partial_output(run_id, step.id)) is not None:
                item.output_content = live  # so that someone who joins late sees the step so far
            out.append(item)
        return RunDetail(
            **RunOut.model_validate(run).model_dump(),
            steps=out,
            steers=[SteerOut.model_validate(s) for s in steers],
        )


@router.post("/branches/{branch_id}/runs", response_model=RunDetail, status_code=201)
async def start_run(
    branch_id: uuid.UUID,
    body: StartRun,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """402, 409 or 429 when the first step cannot start. Unless nothing was stored, the answer names the
    run, which is waiting as `paused`."""
    branch, member = await require_branch(db, branch_id, user.id, "editor")
    await db.close()
    status, stored = await control.start(
        branch, Actor(user, member), goal=body.goal, max_steps=body.max_steps, key=key
    )
    if status != 201:
        return JSONResponse(stored, status_code=status)
    return await _detail(uuid.UUID(stored["run_id"]))


@router.get("/workspaces/{workspace_id}/runs", response_model=Page[RunListItem])
async def list_runs(
    workspace_id: uuid.UUID,
    status: Literal["open", "all"] = "open",
    branch_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[RunListItem]:
    """The live sessions feed: unfinished runs, or with `status=all` the history too."""
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = (
        select(AgentRun)
        .join(Branch, Branch.id == AgentRun.branch_id)
        .where(AgentRun.workspace_id == workspace_id, visible_branches(user.id))
    )
    if status == "open":
        stmt = stmt.where(AgentRun.status.in_(RUN_OPEN_STATUSES))
    if branch_id:
        stmt = stmt.where(AgentRun.branch_id == branch_id)
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, AgentRun, cursor, limit))), limit)
    ids = [r.branch_id for r in rows]
    branches = {b.id: b for b in await db.scalars(select(Branch).where(Branch.id.in_(ids)))}
    alerts = await db.execute(
        select(DriftAlert.source_branch_id, func.count())
        .where(DriftAlert.source_branch_id.in_(ids), DriftAlert.status == "open")
        .group_by(DriftAlert.source_branch_id)
    )
    counts = {row[0]: row[1] for row in alerts}
    latest = await db.execute(
        select(RunStep.run_id, RunStep.step_type)
        .where(RunStep.run_id.in_([r.id for r in rows]))
        .distinct(RunStep.run_id)
        .order_by(RunStep.run_id, RunStep.step_index.desc())
    )
    step_types = {row[0]: row[1] for row in latest}
    items = [
        RunListItem(
            **RunOut.model_validate(r).model_dump(),
            branch_title=branches[r.branch_id].title,
            domain_role=branches[r.branch_id].domain_role,  # type: ignore[arg-type]
            open_alerts=counts.get(r.branch_id, 0),
            current_step_type=step_types.get(r.id),
        )
        for r in rows
    ]
    return Page(items=items, next_cursor=next_cursor)


@router.get("/runs/{run_id}", response_model=RunDetail)
async def get_run(
    run_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> RunDetail:
    await _load(db, run_id, user)
    return await _detail(run_id)


@router.post("/runs/{run_id}/pause", response_model=RunDetail)
async def pause_run(
    run_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> RunDetail:
    """Stops the step in flight, keeps its partial output, and charges only what it used."""
    _, _, actor = await _load(db, run_id, user, "editor")
    await db.close()
    await control.pause(run_id, actor)
    return await _detail(run_id)


@router.post("/runs/{run_id}/resume", response_model=RunDetail)
async def resume_run(
    run_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> RunDetail:
    _, branch, actor = await _load(db, run_id, user, "editor")
    await db.close()
    await control.resume(run_id, branch, actor)
    return await _detail(run_id)


@router.post("/runs/{run_id}/cancel", response_model=RunDetail)
async def cancel_run(
    run_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> RunDetail:
    _, _, actor = await _load(db, run_id, user, "editor")
    await db.close()
    await control.cancel(run_id, actor)
    return await _detail(run_id)


@router.post("/runs/{run_id}/steer", response_model=SteerOut, status_code=201)
async def steer_run(
    run_id: uuid.UUID,
    body: SteerIn,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """First come, first served: the next step reads every waiting instruction in `seq` order."""
    run, branch, actor = await _load(db, run_id, user, "editor")
    idempotent = Idempotent(
        db, str(user.id), key, run.workspace_id, f"runs/{run_id}/steer", body.model_dump()
    )
    if stored := await idempotent.claim():
        return stored[1]
    note = await control.steer(db, run_id, branch, actor, body.content)
    await db.refresh(note)
    out = SteerOut.model_validate(note)
    await idempotent.complete(201, out.model_dump(mode="json"))
    await db.commit()
    await db.close()
    await control.after_steer(run_id, branch, actor, out.seq)
    return out


@router.post("/runs/{run_id}/handoff", response_model=RunDetail)
async def handoff_run(
    run_id: uuid.UUID,
    body: HandoffIn,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    run, branch, actor = await _load(db, run_id, user, "editor")
    idempotent = Idempotent(
        db, str(user.id), key, run.workspace_id, f"runs/{run_id}/handoff", body.model_dump(mode="json")
    )
    if stored := await idempotent.claim():
        return stored[1]
    run, branch = await control.handoff(
        db,
        run_id,
        branch,
        actor,
        expected_state_version=body.expected_state_version,
        target_user_id=body.target_user_id,
        target_domain=body.target_domain,
        note=body.note,
    )
    await db.refresh(run)
    recorded = RunDetail(**RunOut.model_validate(run).model_dump(), steps=[], steers=[])
    await idempotent.complete(200, recorded.model_dump(mode="json"))
    await db.commit()
    await db.close()
    await control.after_handoff(run_id, branch)
    return await _detail(run_id)


@router.post("/runs/{run_id}/claim", response_model=RunDetail)
async def claim_run(
    run_id: uuid.UUID,
    body: ClaimIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> RunDetail:
    """Take the wheel. One of two simultaneous claims wins; the other gets 409 STALE_RUN_STATE."""
    _, branch, actor = await _load(db, run_id, user, "editor")
    await db.close()
    await control.claim(run_id, branch, actor, expected_state_version=body.expected_state_version)
    return await _detail(run_id)


@router.post("/runs/{run_id}/approve-step", response_model=RunDetail)
async def approve_step(
    run_id: uuid.UUID,
    body: ApproveStepIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> RunDetail:
    _, branch, actor = await _load(db, run_id, user, "editor")
    await db.close()
    await control.approve_step(
        run_id,
        branch,
        actor,
        decision=body.decision,
        expected_state_version=body.expected_state_version,
        reason=body.reason,
    )
    return await _detail(run_id)
