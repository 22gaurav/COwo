"""Keeps an open merge request's status in line with the drift alerts on its branch."""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import session_scope
from app.models import Branch, DriftAlert, MergeRequest
from app.services.realtime.hub import hub

CHECKED = ("ready", "conflicted", "blocked_by_drift")


async def open_blockers(db: AsyncSession, branch_id: uuid.UUID) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(DriftAlert)
        .where(
            DriftAlert.source_branch_id == branch_id,
            DriftAlert.status == "open",
            DriftAlert.severity == "blocker",
        )
    )
    return count or 0


def status_for(report: dict[str, Any] | None, blockers: int) -> str:
    if blockers:
        return "blocked_by_drift"
    report = report or {}
    contradiction = any(i["classification"] == "CONTRADICTION" for i in report.get("items", []))
    return "conflicted" if contradiction or report.get("manual_review") else "ready"


async def refresh_gate(branch: Branch) -> None:
    """In its own transaction, after the check: a merge locks the request before the branch, not after."""
    async with session_scope() as db:
        mr = await db.scalar(
            select(MergeRequest)
            .where(MergeRequest.source_branch_id == branch.id, MergeRequest.status.in_(CHECKED))
            .with_for_update()
        )
        if mr is None:
            return
        status = status_for(mr.conflict_report, await open_blockers(db, branch.id))
        if status == mr.status:
            return
        mr.status = status
        await db.commit()
    await hub.branch_event(branch, "pr_analyzed", {"merge_request_id": str(mr.id), "status": status})
