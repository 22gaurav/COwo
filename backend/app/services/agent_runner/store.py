"""Run rows: locking, status changes, and the events that announce them."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import not_found
from app.db.session import session_scope
from app.models import AgentRun, Branch, RunStep, SteerMessage, User
from app.services.realtime.hub import hub


async def lock_run(db: AsyncSession, run_id: uuid.UUID) -> AgentRun:
    run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise not_found("Run")
    return run


def set_status(run: AgentRun, status: str, reason: str | None = None) -> None:
    """Every change of status or driver bumps `state_version`, which hand-off and claim check."""
    run.status, run.error_reason = status, reason
    run.state_version += 1


async def run_steps(db: AsyncSession, run_id: uuid.UUID) -> list[RunStep]:
    return list(
        await db.scalars(
            select(RunStep)
            .where(RunStep.run_id == run_id)
            .order_by(RunStep.step_index)
            .execution_options(populate_existing=True)
        )
    )


async def unread_steers(db: AsyncSession, run_id: uuid.UUID) -> list[tuple[SteerMessage, str]]:
    rows = await db.execute(
        select(SteerMessage, User.display_name)
        .join(User, User.id == SteerMessage.author_id)
        .where(SteerMessage.run_id == run_id, SteerMessage.consumed_at_step_index.is_(None))
        .order_by(SteerMessage.seq)
    )
    return [(row[0], row[1]) for row in rows]


async def unread(db: AsyncSession, step: RunStep) -> None:
    """Puts instructions back in the queue when the step that took them did not finish."""
    await db.execute(
        update(SteerMessage)
        .where(SteerMessage.run_id == step.run_id, SteerMessage.consumed_at_step_index == step.step_index)
        .values(consumed_at_step_index=None)
    )


async def cancel_open_steps(run_id: uuid.UUID) -> list[uuid.UUID]:
    async with session_scope() as db:
        await lock_run(db, run_id)
        ids = []
        for step in await run_steps(db, run_id):
            if step.status == "running" and step.step_type != "approval_gate":
                step.status, step.completed_at = "canceled", datetime.now(UTC)
                step.token_usage = {"aborted": True}
                await unread(db, step)
                ids.append(step.id)
        await db.commit()
    return ids


async def announce_run(branch: Branch, run: AgentRun, event: str = "run_status_changed") -> None:
    await hub.branch_event(
        branch,
        event,
        {
            "run_id": str(run.id),
            "status": run.status,
            "reason": run.error_reason,
            "driver_id": str(run.current_driver_id),
            "state_version": run.state_version,
        },
    )


async def announce_step(branch: Branch, step: RunStep, event: str) -> None:
    await hub.branch_event(
        branch,
        event,
        {
            "run_id": str(step.run_id),
            "step_id": str(step.id),
            "step_index": step.step_index,
            "step_type": step.step_type,
            "status": step.status,
            "driver_id": str(step.actor_driver_id),
        },
    )
