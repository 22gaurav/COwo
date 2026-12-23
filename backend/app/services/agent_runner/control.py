"""What people can do to a run: start, pause, resume, steer, hand off, claim, approve and cancel."""

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, forbidden
from app.core.idempotency import STREAM_LEASE, Idempotent
from app.core.ids import uuid7
from app.core.rbac import can_see_branch, get_workspace, has_role, require_member, require_writable
from app.db.session import session_scope
from app.models import AgentRun, Branch, RunStep, SteerMessage, User, WorkspaceMember
from app.models.runs import RUN_OPEN_STATUSES
from app.services.agent_runner.checks import close_gate
from app.services.agent_runner.runner import branch_slot, runs
from app.services.agent_runner.store import announce_run, announce_step, lock_run, set_status
from app.services.audit import record_audit
from app.services.chat import registry
from app.services.contracts import engine
from app.services.contracts.overrides import accept_contracts, override_alert
from app.services.dag.branches import append_message, is_main, lock_branch
from app.services.realtime.hub import hub

EXTRA_STEPS = 12


@dataclass(frozen=True)
class Actor:
    user: User
    member: WorkspaceMember

    @property
    def id(self) -> uuid.UUID:
        return self.user.id


def _audit(db: AsyncSession, run: AgentRun, actor_id: uuid.UUID, action: str, **payload: Any) -> None:
    record_audit(
        db,
        workspace_id=run.workspace_id,
        actor_id=actor_id,
        action=f"run.{action}",
        target_type="agent_run",
        target_id=run.id,
        payload=payload,
    )


def _require_status(run: AgentRun, *allowed: str) -> None:
    if run.status not in allowed:
        raise AppError(
            409, "RUN_NOT_IN_STATE", f"This run is {run.status.replace('_', ' ')}", {"status": run.status}
        )


def _require_version(run: AgentRun, expected: int) -> None:
    if run.state_version != expected:
        raise AppError(
            409,
            "STALE_RUN_STATE",
            "Someone changed this run a moment ago. Look at it again before you decide.",
            {"expected_version": expected, "current_version": run.state_version, "status": run.status},
        )


async def start(
    branch: Branch, actor: Actor, *, goal: str, max_steps: int, key: str
) -> tuple[int, dict[str, Any]]:
    """(HTTP status, body). A run that cannot pay for its first step is stored as paused, with a 402."""
    if is_main(branch):
        raise AppError(409, "MAIN_IS_LEDGER", "main only records outcomes. Fork a branch for the agent.")
    async with session_scope() as db:
        idempotent = Idempotent(
            db,
            str(actor.id),
            key,
            branch.workspace_id,
            f"branches/{branch.id}/runs",
            {"goal": goal, "max_steps": max_steps},
        )
        if stored := await idempotent.claim(STREAM_LEASE):
            return stored
        await db.commit()
        run_id, run_stored = uuid7(), False
        try:
            async with branch_slot(branch) as slot:
                locked = await lock_branch(db, branch.id)
                require_writable(locked)
                existing = await db.scalar(
                    select(AgentRun.id).where(
                        AgentRun.branch_id == branch.id, AgentRun.status.in_(RUN_OPEN_STATUSES)
                    )
                )
                if existing:
                    raise AppError(
                        409,
                        "RUN_ALREADY_OPEN",
                        "This branch already has an unfinished run. Resume or cancel it first.",
                        {"run_id": str(existing)},
                    )
                run = AgentRun(
                    id=run_id,
                    workspace_id=branch.workspace_id,
                    branch_id=branch.id,
                    goal=goal,
                    status="running",
                    current_driver_id=actor.id,
                    max_steps=max_steps,
                )
                db.add(run)
                await append_message(
                    db, locked, role="user", content=goal, author_id=actor.id, meta={"run_id": str(run_id)}
                )
                _audit(db, run, actor.id, "started", branch_id=str(branch.id))
                await db.commit()
                run_stored = True
                await db.refresh(run)
                await announce_run(locked, run)
                await slot.launch(run_id)
        except AppError as exc:
            if not run_stored:
                await db.rollback()
                await idempotent.release()
                await db.commit()
                raise
            exc.details["run_id"] = str(run_id)
            await idempotent.complete(exc.status, exc.body())
            await db.commit()
            return exc.status, exc.body()
        except BaseException:
            await db.rollback()
            await idempotent.release()
            await db.commit()
            raise
        body = {"run_id": str(run_id)}
        await idempotent.complete(201, body)
        await db.commit()
        return 201, body


async def pause(run_id: uuid.UUID, actor: Actor) -> None:
    async with session_scope() as db:
        run = await lock_run(db, run_id)
        _require_status(run, "queued", "running")
        set_status(run, "paused", "PAUSED_BY_TEAMMATE")
        _audit(db, run, actor.id, "paused")
        await db.commit()
        await db.refresh(run)
        branch = await db.get_one(Branch, run.branch_id)
    await runs.interrupt(run_id)
    await announce_run(branch, run)


async def _go_on(db: AsyncSession, run: AgentRun) -> bool:
    """Puts a waiting run back where it belongs. True: it is running and needs to be launched."""
    if run.pending_approval_payload is not None:
        set_status(run, "awaiting_approval", "BLOCKED_BY_DRIFT")
        return False
    if run.current_step_index >= run.max_steps:
        run.max_steps = run.current_step_index + EXTRA_STEPS
    set_status(run, "running")
    return True


async def resume(run_id: uuid.UUID, branch: Branch, actor: Actor) -> None:
    async with branch_slot(branch) as slot:
        async with session_scope() as db:
            run = await lock_run(db, run_id)
            _require_status(run, "paused")
            if run.current_driver_id != actor.id:
                workspace = await get_workspace(db, run.workspace_id)
                if workspace.billing_mode == "user_byok":
                    raise forbidden(
                        "The next step would use the driver's own API key. Take the wheel instead."
                    )
            running = await _go_on(db, run)
            _audit(db, run, actor.id, "resumed")
            await db.commit()
            await db.refresh(run)
        await announce_run(branch, run)
        if running:
            await slot.launch(run_id)


async def _launch_quietly(run_id: uuid.UUID, slot: Any) -> None:
    """For actions that have already succeeded. If the next step is refused, the run shows why it paused."""
    try:
        await slot.launch(run_id)
    except AppError:
        return


async def steer(
    db: AsyncSession, run_id: uuid.UUID, branch: Branch, actor: Actor, content: str
) -> SteerMessage:
    """Queues an instruction for the next step. The caller commits, then calls `after_steer`.

    The run's row lock hands out the numbers, so two people steering at once both get through, in order.
    """
    run = await lock_run(db, run_id)
    _require_status(run, *RUN_OPEN_STATUSES)
    seq = run.next_steer_seq
    run.next_steer_seq += 1
    note = SteerMessage(
        id=uuid7(), run_id=run.id, workspace_id=run.workspace_id, author_id=actor.id, seq=seq, content=content
    )
    db.add(note)
    locked = await lock_branch(db, branch.id)
    await append_message(
        db,
        locked,
        role="steer",
        content=content,
        author_id=actor.id,
        meta={"run_id": str(run.id), "steer_seq": seq},
    )
    _audit(db, run, actor.id, "steered", seq=seq)
    await db.flush()
    return note


async def after_steer(run_id: uuid.UUID, branch: Branch, actor: Actor, seq: int) -> None:
    await hub.branch_event(
        branch, "steer_queued", {"run_id": str(run_id), "seq": seq, "author_id": str(actor.id)}
    )
    # At an approval gate, a new instruction is the fix: the agent goes back to work at once.
    async with session_scope() as db:
        waiting = await db.scalar(
            select(AgentRun.id).where(AgentRun.id == run_id, AgentRun.status == "awaiting_approval")
        )
    if waiting is None or branch.id in registry.busy:
        return
    async with branch_slot(branch) as slot:
        if await _settle_gate(run_id, branch, actor, "fix", f"Sent back with instruction #{seq}"):
            await _launch_quietly(run_id, slot)


async def _settle_gate(run_id: uuid.UUID, branch: Branch, actor: Actor, outcome: str, note: str) -> bool:
    async with session_scope() as db:
        run = await lock_run(db, run_id)
        if run.status != "awaiting_approval":
            return False
        gate = await close_gate(db, run, outcome, actor.id, note)
        running = await _go_on(db, run)
        await db.commit()
        await db.refresh(run)
    if gate:
        await announce_step(branch, gate, "run_step_completed")
    await announce_run(branch, run)
    return running


async def approve_step(
    run_id: uuid.UUID,
    branch: Branch,
    actor: Actor,
    *,
    decision: Literal["recheck", "accept_contract", "override"],
    expected_state_version: int,
    reason: str,
) -> None:
    """Settles an approval gate. It opens only when no blocker is left, whichever way that came about."""
    async with branch_slot(branch) as slot:
        async with session_scope() as db:
            run = await lock_run(db, run_id)
            _require_status(run, "awaiting_approval")
            _require_version(run, expected_state_version)
            payload = run.pending_approval_payload or {}
            await lock_branch(db, branch.id)
            changed: list[str] = []
            if decision == "accept_contract":
                changed = await accept_contracts(db, branch, actor.member, reason=reason)
            result = await engine.check_branch(db, branch.id)
            if decision == "override":
                for alert in result.blockers:
                    override_alert(db, alert, actor.member, reason)
            left = [a for a in result.open if a.severity == "blocker" and a.status == "open"]
            if left:
                raise AppError(
                    409,
                    "STILL_BLOCKED",
                    "There are still open blockers. Fix them, accept the change, or override with a reason.",
                    {"alert_ids": [str(a.id) for a in left], "messages": [a.message for a in left]},
                )
            if payload.get("unreadable_output") and decision == "recheck" and not reason:
                raise AppError(
                    422,
                    "REASON_REQUIRED",
                    "The agent's output could not be checked. Say why it is safe to go on.",
                )
            _audit(db, run, actor.id, "step_approved", decision=decision, reason=reason)
            await db.commit()
        await engine.announce(result)
        for alert in result.blockers:
            await engine.announce_alert(result.branch, alert, "drift_alert_overridden")
        if changed:
            await hub.broadcast(branch.workspace_id, "contract_updated", {"contract_keys": changed})
            await engine.recheck_dependents(branch.workspace_id, changed, skip=branch.id)
        notes = {
            "recheck": "No open blockers",
            "accept_contract": "The new contract was accepted on main",
            "override": "Blockers overridden",
        }
        note = notes[decision] + (f": {reason}" if reason else "")
        if await _settle_gate(run_id, branch, actor, "continue", note):
            await _launch_quietly(run_id, slot)


async def handoff(
    db: AsyncSession,
    run_id: uuid.UUID,
    branch: Branch,
    actor: Actor,
    *,
    expected_state_version: int,
    target_user_id: uuid.UUID | None,
    target_domain: str | None,
    note: str,
) -> tuple[AgentRun, Branch]:
    """Offers the wheel to a teammate or a team. The caller commits, then calls `after_handoff`."""
    run = await lock_run(db, run_id)
    _require_version(run, expected_state_version)
    _require_status(run, "queued", "running", "paused", "awaiting_approval", "awaiting_handoff")
    if run.current_driver_id != actor.id and not has_role(actor.member, "admin"):
        raise forbidden("Only the current driver or an admin can hand this run off")
    if branch.visibility == "private":
        raise AppError(409, "PRIVATE_BRANCH", "Share the branch with the team before handing it off")
    if target_user_id is not None:
        if target_user_id == run.current_driver_id:
            raise AppError(422, "INVALID_TARGET", "That person is already driving")
        target = await require_member(db, run.workspace_id, target_user_id)
        if not has_role(target, "editor"):
            raise AppError(422, "INVALID_TARGET", "Hand off to someone who can edit")
        name = (await db.get_one(User, target_user_id)).display_name
    else:
        name = f"the {target_domain} team"
    set_status(run, "awaiting_handoff", "HANDED_OFF")
    run.handoff_target_user_id, run.handoff_target_domain = target_user_id, target_domain
    run.handoff_note = note
    locked = await lock_branch(db, branch.id)
    text = f"{actor.user.display_name} handed the run to {name}." + (f"\n\nNote: {note}" if note else "")
    await append_message(
        db, locked, role="handoff", content=text, author_id=actor.id, meta={"run_id": str(run.id)}
    )
    target_id = str(target_user_id) if target_user_id else None
    _audit(db, run, actor.id, "handed_off", target_user_id=target_id, target_domain=target_domain)
    await db.flush()
    return run, locked


async def after_handoff(run_id: uuid.UUID, branch: Branch) -> None:
    await runs.interrupt(run_id)
    async with session_scope() as db:
        run = await db.get_one(AgentRun, run_id)
    await announce_run(branch, run)
    await hub.branch_event(
        branch,
        "handoff_requested",
        {
            "run_id": str(run.id),
            "target_user_id": str(run.handoff_target_user_id) if run.handoff_target_user_id else None,
            "target_domain": run.handoff_target_domain,
        },
    )


def _may_claim(run: AgentRun, actor: Actor) -> bool:
    """An offer to one person or team is theirs. The person who made it can take it back, and an admin can
    step in so that a run is never stuck."""
    if (
        run.status != "awaiting_handoff"
        or has_role(actor.member, "admin")
        or run.current_driver_id == actor.id
    ):
        return True
    if run.handoff_target_user_id is not None:
        return run.handoff_target_user_id == actor.id
    return run.handoff_target_domain in (None, actor.member.domain_role)


async def claim(run_id: uuid.UUID, branch: Branch, actor: Actor, *, expected_state_version: int) -> None:
    """Take the wheel: from here on, steps are charged to the new driver. Nothing is copied or re-prompted."""
    async with branch_slot(branch) as slot:
        async with session_scope() as db:
            run = await lock_run(db, run_id)
            _require_version(run, expected_state_version)
            _require_status(run, "awaiting_handoff", "paused", "awaiting_approval")
            if not _may_claim(run, actor):
                raise forbidden("This run was offered to someone else")
            previous = run.current_driver_id
            if previous != actor.id:
                former = await db.get_one(User, previous)
                locked = await lock_branch(db, branch.id)
                await append_message(
                    db,
                    locked,
                    role="handoff",
                    content=f"{actor.user.display_name} took the wheel from {former.display_name}.",
                    author_id=actor.id,
                    meta={"run_id": str(run.id)},
                )
            run.current_driver_id = actor.id
            run.handoff_target_user_id = run.handoff_target_domain = run.handoff_note = None
            running = await _go_on(db, run)
            _audit(db, run, actor.id, "claimed", previous_driver_id=str(previous))
            await db.commit()
            await db.refresh(run)
        await announce_run(branch, run, "driver_changed")
        if running:
            await _launch_quietly(run_id, slot)


async def cancel(run_id: uuid.UUID, actor: Actor) -> None:
    async with session_scope() as db:
        run = await lock_run(db, run_id)
        _require_status(run, *RUN_OPEN_STATUSES)
        branch = await db.get_one(Branch, run.branch_id)
        if actor.id not in (run.current_driver_id, branch.owner_id) and not has_role(actor.member, "admin"):
            raise forbidden("Only the driver, the branch owner or an admin can cancel this run")
        await close_run(db, run, "CANCELED_BY_TEAMMATE")
        _audit(db, run, actor.id, "canceled")
        await db.commit()
        await db.refresh(run)
    await runs.interrupt(run_id)
    await announce_run(branch, run)


async def close_run(db: AsyncSession, run: AgentRun, reason: str) -> None:
    """The caller holds the run lock."""
    if run.pending_approval_payload:
        gate = await db.get(RunStep, uuid.UUID(run.pending_approval_payload["step_id"]))
        if gate is not None:
            gate.status = "canceled"
        run.pending_approval_payload = None
    set_status(run, "canceled", reason)


async def close_branch_runs(branch_id: uuid.UUID, reason: str) -> None:
    """A merged or archived branch is read-only, so whatever was still open on it ends."""
    async with session_scope() as db:
        found = await db.scalars(
            select(AgentRun.id).where(AgentRun.branch_id == branch_id, AgentRun.status.in_(RUN_OPEN_STATUSES))
        )
        for run_id in list(found):
            run = await lock_run(db, run_id)
            if run.status in RUN_OPEN_STATUSES:
                await close_run(db, run, reason)
                await db.commit()
                await db.refresh(run)
                await runs.interrupt(run_id)
                await announce_run(await db.get_one(Branch, branch_id), run)


async def driver_left(workspace_id: uuid.UUID, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Their unfinished runs wait for a new driver with everything done so far, and the owners are told."""
    async with session_scope() as db:
        found = list(
            await db.scalars(
                select(AgentRun.id).where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.current_driver_id == user_id,
                    AgentRun.status.in_(RUN_OPEN_STATUSES),
                )
            )
        )
        owners = set(
            await db.scalars(
                select(WorkspaceMember.user_id).where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.role == "owner",
                    WorkspaceMember.status == "active",
                )
            )
        )
    waiting = []
    for run_id in found:
        async with session_scope() as db:
            run = await lock_run(db, run_id)
            if run.status not in RUN_OPEN_STATUSES or run.current_driver_id != user_id:
                continue
            branch = await db.get_one(Branch, run.branch_id)
            if branch.status not in engine.OPEN_BRANCH:
                await close_run(db, run, "BRANCH_CLOSED")
            else:
                set_status(run, "awaiting_handoff", "DRIVER_LEFT")
                run.handoff_target_user_id = run.handoff_target_domain = None
                waiting.append(run_id)
            await db.commit()
            await db.refresh(run)
        await runs.interrupt(run_id)
        await announce_run(branch, run)
        if run.status == "awaiting_handoff" and can_see_branch(branch, next(iter(owners), user_id)):
            await hub.broadcast(workspace_id, "run_needs_driver", {"run_id": str(run_id)}, audience=owners)
    return waiting
