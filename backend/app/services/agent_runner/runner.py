"""Executes agent runs one step at a time.

Every step is its own unit: reserve credits and store the step row, call the model, then settle and store the
result. The run row is locked first in every transaction (run, subscription, member, branch), so pausing,
steering, handing off and finishing a step can never interleave badly. Only the model call itself happens
outside a transaction, in a task that any teammate can interrupt.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.ids import uuid7
from app.core.rbac import can_see_branch, get_workspace, has_role
from app.db.session import session_scope
from app.models import AgentRun, Branch, Message, RunStep, SteerMessage, WorkspaceMember
from app.services.agent_runner import checks
from app.services.agent_runner.machine import MODEL_STEPS, Situation, instruction, last_work, next_step
from app.services.agent_runner.store import (
    announce_run,
    announce_step,
    cancel_open_steps,
    lock_run,
    run_steps,
    set_status,
    unread,
    unread_steers,
)
from app.services.agent_runner.work import parse_work
from app.services.billing import ledger
from app.services.billing.resolver import authorize
from app.services.chat import announce_warnings, registry
from app.services.contracts import engine
from app.services.contracts.ledger import active_contracts, branch_proposals, prompt_context, record_proposals
from app.services.dag.ancestry import context_ancestry
from app.services.dag.branches import append_message, lock_branch
from app.services.dag.compaction import compact_if_needed
from app.services.llm_router import demo_limits
from app.services.llm_router.prompt import build_plan, plan_tokens
from app.services.llm_router.types import LLMRequest
from app.services.model_call import ModelCall
from app.services.people import display_names
from app.services.realtime.hub import hub

logger = logging.getLogger(__name__)
DELTA_INTERVAL = 0.08
SETTLE_TIMEOUT = 15
RESTARTED = "SERVER_RESTARTED"


@dataclass
class Execution:
    """A step in flight."""

    run_id: uuid.UUID
    step: RunStep
    branch: Branch
    call: ModelCall | None = None
    ancestry: list[Message] = field(default_factory=list)
    sent: int = 0  # characters of output already broadcast


@dataclass
class Drive:
    """The task that takes a run from step to step until something stops it."""

    branch: Branch
    task: "asyncio.Task[None] | None" = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    execution: Execution | None = None
    shutting_down: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def interrupt(self) -> None:
        self.stop.set()
        if self.execution and self.execution.call:
            self.execution.call.stop.set()


class RunRegistry:
    """Runs being driven by this process."""

    def __init__(self) -> None:
        self.drives: dict[uuid.UUID, Drive] = {}

    async def interrupt(self, run_id: uuid.UUID) -> None:
        """Stops the step in flight and waits until it is stored and settled, so unused credits are back
        in the pool when the caller answers."""
        drive = self.drives.get(run_id)
        if drive is None:
            return
        drive.interrupt()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(drive.done.wait(), SETTLE_TIMEOUT)

    def partial_output(self, run_id: uuid.UUID, step_id: uuid.UUID) -> str | None:
        drive = self.drives.get(run_id)
        if drive and drive.execution and drive.execution.call and drive.execution.step.id == step_id:
            return drive.execution.call.text
        return None

    def visibility_changed(self, branch: Branch) -> None:
        """Live text must stop reaching the team the moment a branch becomes private."""
        for drive in self.drives.values():
            for held in (drive.branch, drive.execution.branch if drive.execution else None):
                if held is not None and held.id == branch.id:
                    held.visibility, held.owner_id = branch.visibility, branch.owner_id

    async def drain(self) -> None:
        for drive in self.drives.values():
            drive.shutting_down = True
        await asyncio.gather(*(self.interrupt(run_id) for run_id in list(self.drives)))


runs = RunRegistry()


# --- events ---------------------------------------------------------------------------------------------


async def _send_deltas(execution: Execution) -> None:
    """Broadcasts what is new since last time. `offset` lets a client that joined late notice a gap."""
    assert execution.call is not None
    text = execution.call.text
    if len(text) > execution.sent:
        data = {
            "run_id": str(execution.run_id),
            "step_id": str(execution.step.id),
            "offset": execution.sent,
            "text": text[execution.sent :],
        }
        execution.sent = len(text)
        await hub.branch_event(execution.branch, "run_step_delta", data)


async def _stream_deltas(execution: Execution) -> None:
    # Batched and apart from the model call, so a slow viewer cannot slow the agent down.
    while True:
        await asyncio.sleep(DELTA_INTERVAL)
        await _send_deltas(execution)


# --- one step -------------------------------------------------------------------------------------------


async def _driver_problem(db: AsyncSession, run: AgentRun, branch: Branch) -> str | None:
    member = await db.scalar(
        select(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == run.workspace_id, WorkspaceMember.user_id == run.current_driver_id
        )
        .execution_options(populate_existing=True)
    )
    if member is None or member.status != "active":
        return "DRIVER_LEFT"
    if not has_role(member, "editor") or not can_see_branch(branch, run.current_driver_id):
        return "DRIVER_CANNOT_EDIT"
    return None


async def _begin_step(run_id: uuid.UUID) -> Execution | None:
    """Stores the next step and reserves its credits, or ends the run. None: there is nothing to execute."""
    async with session_scope() as db:
        run = await lock_run(db, run_id)
        if run.status != "running":
            return None
        branch = await db.get_one(Branch, run.branch_id, populate_existing=True)
        if branch.status not in engine.OPEN_BRANCH:
            set_status(run, "canceled", "BRANCH_CLOSED")
        elif problem := await _driver_problem(db, run, branch):
            set_status(run, "awaiting_handoff", problem)
        else:
            steps = await run_steps(db, run_id)
            steers = await unread_steers(db, run_id)
            upcoming = next_step(Situation(steps, bool(steers), run.current_step_index, run.max_steps))
            if upcoming.kind is None:
                set_status(run, "completed")
            elif upcoming.out_of_steps:
                set_status(run, "paused", "MAX_STEPS_REACHED")
            else:
                execution = await _store_step(db, run, branch, upcoming.kind, steps, steers)
                await db.commit()
                await announce_step(branch, execution.step, "run_step_started")
                return execution
        await db.commit()
        await db.refresh(run)
        await announce_run(branch, run)
        return None


async def _store_step(
    db: AsyncSession,
    run: AgentRun,
    branch: Branch,
    kind: str,
    steps: list[RunStep],
    steers: list[tuple[SteerMessage, str]],
) -> Execution:
    step = RunStep(
        id=uuid7(),
        run_id=run.id,
        workspace_id=run.workspace_id,
        branch_id=branch.id,
        step_index=run.current_step_index,
        step_type=kind,
        status="running",
        actor_driver_id=run.current_driver_id,
        input_summary={},
    )
    execution = Execution(run.id, step, branch)
    db.add(step)
    if kind in MODEL_STEPS:
        # All of them, in order, in the same transaction that records which step read them.
        queue = [
            {"seq": s.seq, "author_id": str(s.author_id), "author": name, "content": s.content}
            for s, name in steers
        ]
        for steer, _ in steers:
            steer.consumed_at_step_index = step.step_index
        step.input_summary = {"steers": queue} if queue else {}
        await _prepare_call(db, run, branch, execution, queue, steps)
    run.current_step_index += 1
    await db.flush()
    return execution


async def _prepare_call(
    db: AsyncSession,
    run: AgentRun,
    branch: Branch,
    execution: Execution,
    queue: list[dict[str, Any]],
    steps: list[RunStep],
) -> None:
    kind = execution.step.step_type
    workspace = await get_workspace(db, run.workspace_id)
    execution.ancestry = ancestry = await context_ancestry(db, branch)
    plan = build_plan(
        ancestry,
        fork_message_id=branch.fork_message_id,
        is_main=False,
        workspace_context=workspace.shared_context,
        contracts=await prompt_context(db, run.workspace_id),
        alerts=await engine.alert_summary(db, branch),
        names=await display_names(db, ancestry),
        instruction=instruction(kind, run, branch, queue),
    )
    await db.flush()  # the step row must exist before the ledger refers to it
    route = await authorize(
        db,
        workspace,
        key=f"step:{execution.step.id}",
        user_id=run.current_driver_id,
        branch_id=branch.id,
        run_step_id=execution.step.id,
        provider=branch.model_provider,
        model=branch.model_name,
        input_tokens=plan_tokens(plan),
    )
    if route.is_demo_free_tier:
        await demo_limits.consume_daily_turn(db, run.workspace_id)
        demo_limits.check_burst(run.current_driver_id)
    proposals = await branch_proposals(db, branch.id)
    contracts = {
        k: {"contract_type": k[0], "contract_key": k[1], "schema_json": c.schema_json}
        for k, c in (await active_contracts(db, run.workspace_id)).items()
    }
    for p in proposals:
        if p.action == "define":
            contracts[(p.contract_type, p.contract_key)] = {
                "contract_type": p.contract_type,
                "contract_key": p.contract_key,
                "schema_json": p.schema,
            }
    first = last_work(steps) is None
    execution.call = ModelCall(
        route,
        LLMRequest(
            plan=plan,
            max_output_tokens=route.max_output_tokens,
            cache_key=str(branch.id),
            task="agent",
            mock_payload={
                "step": kind,
                "goal": run.goal,
                "instructions": [*([run.goal] if first else []), *(s["content"] for s in queue)],
                "steers": queue,
                "contracts": list(contracts.values()),
                "proposed_keys": [p.contract_key for p in proposals],
            },
        ),
        on_text=lambda _text: None,
    )


async def _finish_model_step(execution: Execution, drive: Drive) -> bool:
    """Settles, stores the output as a step and as a message in the thread. True: go on to the next step."""
    call, step = execution.call, execution.step
    assert call is not None
    usage, cost, meta = call.outcome(execution.ancestry, step.actor_driver_id)
    text, error, warnings = call.text, call.error, []
    async with session_scope() as db:
        run = await lock_run(db, execution.run_id)
        if reservation := call.route.reservation:
            await ledger.lock_accounts(db, reservation)
        branch = await lock_branch(db, run.branch_id)
        message_id = None
        if text.strip():
            message = await append_message(
                db,
                branch,
                role="assistant",
                content=text,
                token_count=usage.output_tokens or None,
                meta={
                    **meta,
                    "run_id": str(run.id),
                    "step_index": step.step_index,
                    "step_type": step.step_type,
                },
            )
            message_id = message.id
        if reservation:
            warnings = await ledger.settle(db, reservation, cost=cost, usage=usage, message_id=message_id)
        stored = await db.get_one(RunStep, step.id)
        stored.status = "failed" if error else "canceled" if call.aborted else "completed"
        stored.output_content = text
        stored.token_usage = meta
        stored.completed_at = datetime.now(UTC)
        if stored.status != "completed":
            await unread(db, stored)  # the next attempt has to follow those instructions
        if stored.status == "completed" and stored.step_type == "execute":
            work = parse_work(text)
            stored.proposed_contracts = [p.model_dump() for p in work.block.contracts]
            await record_proposals(db, branch, work.block.contracts)
        stopped = run.status == "running" and (error is not None or call.aborted)
        if stopped:
            # A refused or failed step is not the end: anyone can fix the cause and resume.
            set_status(
                run, "paused", error.code if error else RESTARTED if drive.shutting_down else "INTERRUPTED"
            )
        await db.commit()
        await db.refresh(run)
        go_on = run.status == "running"
        execution.step = stored
    execution.branch = branch
    await announce_step(branch, stored, "run_step_completed")
    if stopped:
        await announce_run(branch, run)
    await announce_warnings(branch, step.actor_driver_id, warnings)
    return go_on


async def _execute(execution: Execution, drive: Drive) -> bool:
    if execution.call is None:
        return await checks.run_deterministic_step(execution)
    sender = asyncio.create_task(_stream_deltas(execution))
    try:
        if drive.stop.is_set():
            execution.call.stop.set()
        await execution.call.run()
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
    await _send_deltas(execution)
    return await _finish_model_step(execution, drive)


# --- driving a run --------------------------------------------------------------------------------------


async def _park(run_id: uuid.UUID, reason: str) -> None:
    """A step could not start, so nothing was charged: the run waits, with the reason on it."""
    async with session_scope() as db:
        run = await lock_run(db, run_id)
        if run.status != "running":
            return
        set_status(run, "paused", reason)
        await db.commit()
        await db.refresh(run)
        branch = await db.get_one(Branch, run.branch_id)
    await announce_run(branch, run)


async def _next(drive: Drive, run_id: uuid.UUID, *, patient: bool) -> Execution | None:
    """Starts the next step. `patient`: wait out the free tier's per-minute limit instead of stopping."""
    while True:
        try:
            async with session_scope() as db:
                driver_id = await db.scalar(
                    select(AgentRun.current_driver_id).where(
                        AgentRun.id == run_id, AgentRun.status == "running"
                    )
                )
            if driver_id is not None:
                await compact_if_needed(drive.branch, driver_id, "")
            return await _begin_step(run_id)
        except AppError as exc:
            if not (patient and exc.code == "DEMO_BURST_LIMIT"):
                await _park(run_id, exc.code)
                raise
            try:
                await asyncio.wait_for(drive.stop.wait(), exc.details["retry_after_seconds"])
            except TimeoutError:
                continue
            if drive.shutting_down:
                await _park(run_id, RESTARTED)
            return None


async def _drive(run_id: uuid.UUID, drive: Drive, execution: Execution | None) -> None:
    try:
        while execution is not None:
            drive.execution = execution
            go_on = await _execute(execution, drive)
            drive.execution = None
            if not go_on:
                break
            if drive.shutting_down:
                await _park(run_id, RESTARTED)
                break
            execution = await _next(drive, run_id, patient=True)
    except AppError as exc:
        logger.info("run paused: %s", exc.code)
    except Exception:
        # Credits still held are released by the reaper. The run can be resumed from its last stored step.
        logger.exception("run step crashed")
        try:
            await cancel_open_steps(run_id)
            await _park(run_id, "INTERNAL")
        except Exception:
            logger.exception("could not park run")
    finally:
        runs.drives.pop(run_id, None)
        registry.release(drive.branch.id)
        drive.done.set()


@asynccontextmanager
async def branch_slot(branch: Branch) -> AsyncIterator["Launcher"]:
    """Holds the branch's writer slot while a run's status changes, then hands it to the driving task."""
    registry.acquire(branch.id, "agent")
    launcher = Launcher(branch)
    try:
        yield launcher
    finally:
        if not launcher.launched:
            registry.release(branch.id)


class Launcher:
    def __init__(self, branch: Branch) -> None:
        self.branch = branch
        self.launched = False

    async def launch(self, run_id: uuid.UUID) -> None:
        """Starts the next step now, so that a refusal (402, 409, 429) reaches the caller, and leaves the
        rest to a background task. The run is already `running` in the database."""
        drive = Drive(self.branch)
        runs.drives[run_id] = drive
        try:
            execution = await _next(drive, run_id, patient=False)
        except BaseException as exc:
            runs.drives.pop(run_id, None)
            drive.done.set()
            if not isinstance(exc, AppError):
                await _park(run_id, "INTERNAL")
            raise
        self.launched = True
        drive.task = asyncio.create_task(_drive(run_id, drive, execution))
        if execution is None:
            await drive.task


async def recover_interrupted_runs() -> None:
    """At startup no run can really be running: this process has just begun. Completed steps are kept; the
    one in flight is canceled and its credits come back. Resuming is a person's decision."""
    async with session_scope() as db:
        found = list(await db.scalars(select(AgentRun.id).where(AgentRun.status.in_(("queued", "running")))))
    for run_id in found:
        for step_id in await cancel_open_steps(run_id):
            await ledger.release_key(f"step:{step_id}", reason="server_restarted")
        async with session_scope() as db:
            run = await lock_run(db, run_id)
            set_status(run, "paused", RESTARTED)
            await db.commit()
    if found:
        logger.warning("paused %d agent runs that were interrupted by a restart", len(found))
