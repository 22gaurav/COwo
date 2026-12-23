"""Stubs for external agents (Claude Code, Cursor, Codex) and GitHub.

They see main's ledger only: never branches, messages or people. Nothing here calls a model or writes data.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import In, Out
from app.core.auth import current_user
from app.core.errors import AppError
from app.core.rbac import get_workspace, require_member
from app.db.session import get_db
from app.models import User, Workspace
from app.services.audit import record_audit
from app.services.contracts.engine import evaluate
from app.services.contracts.ledger import active_contracts, active_rules, bundle
from app.services.contracts.schemas import Proposal
from app.services.contracts.validator import Proposed
from app.services.integrations import tokens

router = APIRouter(tags=["integrations"])


class TokenOut(Out):
    enabled: bool
    token: str | None = None  # only in the answer that creates it


class CheckIn(In):
    contracts: Annotated[list[Proposal], Field(min_length=1, max_length=50)]


class CheckOut(Out):
    ok: bool  # False: at least one blocker
    findings: list[dict[str, Any]]


class WebhookIn(In):
    """GitHub sends far more. Only what a future PR comment needs is read."""

    model_config = {"extra": "ignore"}
    action: Annotated[str, Field(max_length=60)] | None = None
    contracts: Annotated[list[Proposal], Field(max_length=50)] = []


class WebhookOut(Out):
    accepted: bool
    event: str
    posted: bool = False
    comment_preview: str


async def integration_workspace(
    authorization: str | None = Header(default=None), db: AsyncSession = Depends(get_db)
) -> Workspace:
    scheme, _, token = (authorization or "").partition(" ")
    found = await tokens.find_workspace(db, token.strip()) if scheme.lower() == "bearer" else None
    if found is None:
        raise AppError(
            401,
            "INTEGRATION_TOKEN_INVALID",
            "Send the workspace's integration token. An admin can create one in the workspace settings.",
        )
    return found


@router.get("/workspaces/{workspace_id}/integration-token", response_model=TokenOut)
async def token_status(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> TokenOut:
    await require_member(db, workspace_id, user.id, "admin")
    return TokenOut(enabled=(await get_workspace(db, workspace_id)).integration_token_hash is not None)


async def _set_token(db: AsyncSession, workspace_id: uuid.UUID, user: User, enable: bool) -> TokenOut:
    await require_member(db, workspace_id, user.id, "admin")
    workspace = await get_workspace(db, workspace_id)
    token = tokens.issue(workspace) if enable else None
    if not enable:
        workspace.integration_token_hash = None
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="integrations.enabled" if enable else "integrations.disabled",
        target_type="workspace",
        target_id=workspace_id,
    )
    await db.commit()
    return TokenOut(enabled=enable, token=token)


@router.post("/workspaces/{workspace_id}/integration-token", response_model=TokenOut)
async def create_token(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> TokenOut:
    """Turns integrations on. Creating a new token ends the old one."""
    return await _set_token(db, workspace_id, user, True)


@router.delete("/workspaces/{workspace_id}/integration-token", response_model=TokenOut)
async def delete_token(
    workspace_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> TokenOut:
    return await _set_token(db, workspace_id, user, False)


@router.get("/integrations/mcp/context")
async def mcp_context(
    workspace: Workspace = Depends(integration_workspace), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await bundle(db, workspace.id)


async def _check(db: AsyncSession, workspace_id: uuid.UUID, contracts: list[Proposal]) -> CheckOut:
    active = {k: c.schema_json for k, c in (await active_contracts(db, workspace_id)).items()}
    proposals = [Proposed(c.contract_type, c.contract_key, c.action, c.schema_json) for c in contracts]
    findings = evaluate(proposals, active, await active_rules(db, workspace_id))
    return CheckOut(
        ok=not any(f.severity == "blocker" for f in findings), findings=[f.as_dict() for f in findings]
    )


@router.post("/integrations/mcp/check-contract", response_model=CheckOut)
async def mcp_check_contract(
    body: CheckIn,
    workspace: Workspace = Depends(integration_workspace),
    db: AsyncSession = Depends(get_db),
) -> CheckOut:
    """The same deterministic check that branches get. No model call, and nothing is stored."""
    return await _check(db, workspace.id, body.contracts)


@router.post("/integrations/github/webhook", response_model=WebhookOut, status_code=202)
async def github_webhook(
    body: WebhookIn,
    workspace: Workspace = Depends(integration_workspace),
    x_github_event: Annotated[str, Header(max_length=60)] = "ping",
    db: AsyncSession = Depends(get_db),
) -> WebhookOut:
    """A stub: it answers with the comment it would post on the pull request, and calls nobody."""
    result = await _check(db, workspace.id, body.contracts)
    lines = [f"- **{f['severity']}** {f['message']}" for f in result.findings]
    preview = "\n".join(lines) or "No contract or security drift found."
    return WebhookOut(accepted=True, event=x_github_event, comment_preview=preview)
