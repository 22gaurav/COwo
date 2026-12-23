"""Files drafted in a branch of a new project. This does not replace a Git repository."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import AfterValidator, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import In, Out, Page
from app.core.auth import current_user
from app.core.errors import AppError, not_found
from app.core.pagination import MAX_LIMIT
from app.core.paths import repo_path
from app.core.rbac import require_branch, require_writable
from app.db.session import get_db
from app.models import User, WorkspaceArtifact
from app.services.agent_runner.checks import save_file
from app.services.agent_runner.work import MAX_FILE_CHARS
from app.services.contracts import engine
from app.services.dag.branches import is_main, lock_branch
from app.services.realtime.hub import hub

router = APIRouter(tags=["artifacts"])


class ArtifactIn(In):
    file_path: Annotated[str, Field(max_length=300), AfterValidator(repo_path)]
    content: Annotated[str, Field(max_length=MAX_FILE_CHARS)] | None  # null removes the draft


class ArtifactOut(Out):
    id: uuid.UUID
    branch_id: uuid.UUID
    file_path: str
    content: str
    content_hash: str
    is_merged: bool
    updated_at: datetime


@router.get("/branches/{branch_id}/artifacts", response_model=Page[ArtifactOut])
async def list_artifacts(
    branch_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = 50,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[ArtifactOut]:
    """In path order; the cursor is the last path seen. On main: the newest merged draft of each file."""
    branch, _ = await require_branch(db, branch_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = select(WorkspaceArtifact)
    if is_main(branch):
        stmt = (
            stmt.where(
                WorkspaceArtifact.workspace_id == branch.workspace_id, WorkspaceArtifact.is_merged.is_(True)
            )
            .distinct(WorkspaceArtifact.file_path)
            .order_by(WorkspaceArtifact.file_path, WorkspaceArtifact.updated_at.desc())
        )
    else:
        stmt = stmt.where(WorkspaceArtifact.branch_id == branch.id).order_by(WorkspaceArtifact.file_path)
    if cursor:
        stmt = stmt.where(WorkspaceArtifact.file_path > cursor)
    rows = list(await db.scalars(stmt.limit(limit + 1)))
    more = len(rows) > limit
    return Page(
        items=[ArtifactOut.model_validate(r) for r in rows[:limit]],
        next_cursor=rows[limit - 1].file_path if more else None,
    )


@router.put("/branches/{branch_id}/artifacts", response_model=ArtifactOut | None)
async def put_artifact(
    branch_id: uuid.UUID,
    body: ArtifactIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceArtifact | None:
    """Refuses a path that belongs to another team, and raises an alert so that both teams see the attempt.
    Overriding that alert lets the write through."""
    await require_branch(db, branch_id, user.id, "editor")
    branch = await lock_branch(db, branch_id)
    if is_main(branch):
        raise AppError(409, "MAIN_IS_PROTECTED", "main changes through a merge, not directly")
    require_writable(branch)
    if body.content is None:
        gone = await db.execute(
            delete(WorkspaceArtifact)
            .where(WorkspaceArtifact.branch_id == branch.id, WorkspaceArtifact.file_path == body.file_path)
            .returning(WorkspaceArtifact.id)
        )
        if gone.first() is None:
            raise not_found("File")
        saved = None
    else:
        finding = await engine.path_finding(db, branch, body.file_path)
        if finding:
            live = next(
                (a for a in await engine.live_alerts(db, branch.id) if a.fingerprint == finding.fingerprint),
                None,
            )
            if live is None or live.status == "open":
                alert = live or await engine.raise_alert(db, branch, finding)
                await db.commit()
                if live is None:
                    await engine.announce(engine.CheckResult(branch, open=[alert], created=[alert]))
                raise AppError(
                    409,
                    "PATH_OWNERSHIP_OVERLAP",
                    finding.message,
                    {"alert_id": str(alert.id), **finding.diff},
                )
        saved = await save_file(db, branch, body.file_path, body.content)
    result = await engine.check_branch(db, branch.id)
    await db.commit()
    await engine.announce(result)
    await hub.branch_event(branch, "artifacts_updated")
    return saved
