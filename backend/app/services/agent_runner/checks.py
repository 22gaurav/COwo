"""The steps that need no model: storing drafted files, and checking contracts and security rules."""

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.db.session import session_scope
from app.models import AgentRun, Branch, DriftAlert, RunStep, WorkspaceArtifact
from app.services.agent_runner.machine import last_work
from app.services.agent_runner.store import announce_run, announce_step, lock_run, run_steps, set_status
from app.services.agent_runner.work import Work, parse_work
from app.services.contracts import engine
from app.services.contracts.ledger import branch_proposals
from app.services.contracts.semantic import check_decisions
from app.services.contracts.validator import Finding
from app.services.dag.branches import lock_branch
from app.services.realtime.hub import hub

if TYPE_CHECKING:
    from app.services.agent_runner.runner import Execution

logger = logging.getLogger(__name__)


async def save_file(db: AsyncSession, branch: Branch, path: str, content: str) -> WorkspaceArtifact:
    values: dict[str, Any] = {
        "content": content,
        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        "is_merged": False,
        "updated_at": func.now(),
    }
    stmt = insert(WorkspaceArtifact).values(
        id=uuid7(), workspace_id=branch.workspace_id, branch_id=branch.id, file_path=path, **values
    )
    saved = await db.scalar(
        stmt.on_conflict_do_update(index_elements=["branch_id", "file_path"], set_=values)
        .returning(WorkspaceArtifact)
        .execution_options(populate_existing=True)
    )
    assert saved is not None
    return saved


async def run_deterministic_step(execution: "Execution") -> bool:
    """True: go on to the next step."""
    if execution.step.step_type == "artifact_write":
        return await _write_files(execution)
    return await _check_contracts(execution)


async def _work_of(db: AsyncSession, run_id: uuid.UUID) -> Work:
    step = last_work(await run_steps(db, run_id))
    return parse_work(step.output_content) if step else Work()


async def _write_files(execution: "Execution") -> bool:
    async with session_scope() as db:
        run = await lock_run(db, execution.run_id)
        branch = await lock_branch(db, run.branch_id)
        files = (await _work_of(db, run.id)).block.files
        for file in files:
            await save_file(db, branch, file.path, file.content)
        step = await db.get_one(RunStep, execution.step.id)
        step.status, step.completed_at = "completed", datetime.now(UTC)
        step.output_content = "\n".join(f"Drafted {f.path}" for f in files)
        step.input_summary = {"files": [f.path for f in files]}
        await db.commit()
        go_on = run.status == "running"
    await announce_step(branch, step, "run_step_completed")
    await hub.branch_event(branch, "artifacts_updated", {"run_id": str(execution.run_id)})
    return go_on


def _report(open_alerts: list[DriftAlert], checked: int, unreadable: bool) -> str:
    lines = [f"Checked {checked} contract{'' if checked == 1 else 's'} against main and the security rules."]
    if unreadable:
        lines.append("The agent's contract block could not be read, so a person has to look at this step.")
    lines += [f"[{a.severity}] {a.message}" for a in open_alerts]
    if not open_alerts and not unreadable:
        lines.append("No drift found.")
    return "\n".join(lines)


async def _check_contracts(execution: "Execution") -> bool:
    async with session_scope() as db:
        work = await _work_of(db, execution.run_id)
    semantic: list[Finding] | None = None
    if work.block.decisions:
        # Second and optional: wording that a schema cannot express. It can warn, but never block.
        semantic = await check_decisions(
            execution.branch,
            [d.model_dump() for d in work.block.decisions],
            payer_id=execution.step.actor_driver_id,
        )

    async with session_scope() as db:
        run = await lock_run(db, execution.run_id)
        result = await engine.check_branch(
            db, run.branch_id, run_id=run.id, step_id=execution.step.id, semantic=semantic
        )
        proposals = await branch_proposals(db, run.branch_id)
        step = await db.get_one(RunStep, execution.step.id)
        step.status, step.completed_at = "completed", datetime.now(UTC)
        step.input_summary = {"contracts": [p.contract_key for p in proposals]}
        step.output_content = _report(result.open, len(proposals), work.unreadable)
        blockers = result.blockers
        gate = None
        if blockers or work.unreadable:
            gate = await open_gate(db, run, blockers, unreadable=work.unreadable)
            if run.status == "running":
                set_status(run, "awaiting_approval", "BLOCKED_BY_DRIFT" if blockers else "UNREADABLE_OUTPUT")
        await db.commit()
        await db.refresh(run)
        go_on = run.status == "running"
    branch = result.branch
    await engine.announce(result)
    await announce_step(branch, step, "run_step_completed")
    if gate is not None:
        await announce_step(branch, gate, "run_step_started")
        await announce_run(branch, run)
    return go_on


async def open_gate(
    db: AsyncSession, run: AgentRun, blockers: list[DriftAlert], *, unreadable: bool = False
) -> RunStep:
    """The approval gate is a step like any other; it stays `running` until a person settles it."""
    gate = RunStep(
        id=uuid7(),
        run_id=run.id,
        workspace_id=run.workspace_id,
        branch_id=run.branch_id,
        step_index=run.current_step_index,
        step_type="approval_gate",
        status="running",
        actor_driver_id=run.current_driver_id,
        input_summary={},
    )
    db.add(gate)
    run.current_step_index += 1
    run.pending_approval_payload = {
        "step_id": str(gate.id),
        "alert_ids": [str(a.id) for a in blockers],
        "unreadable_output": unreadable,
    }
    await db.flush()
    return gate


async def close_gate(
    db: AsyncSession, run: AgentRun, outcome: str, actor_id: uuid.UUID, note: str
) -> RunStep | None:
    """outcome: `fix` sends the agent back to work, `continue` lets it go on."""
    if run.pending_approval_payload is None:
        return None
    gate = await db.scalar(
        select(RunStep).where(RunStep.id == uuid.UUID(run.pending_approval_payload["step_id"]))
    )
    run.pending_approval_payload = None
    if gate is None:
        return None
    gate.status, gate.completed_at = "completed", datetime.now(UTC)
    gate.input_summary = {"outcome": outcome, "settled_by": str(actor_id)}
    gate.output_content = note
    await db.flush()
    return gate
