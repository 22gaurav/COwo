"""The contract ledger, the security rules, and the drift alerts that compare branches against both."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import StringConstraints
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import DomainRole, In, Out, Page
from app.core.auth import current_user
from app.core.errors import AppError, forbidden, not_found
from app.core.ids import uuid7
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, paginate, split_page
from app.core.rbac import has_role, require_branch, require_member, require_writable, visible_branches
from app.db.session import get_db
from app.models import Branch, BranchContract, Contract, DriftAlert, SecurityInvariant, User, WorkspaceMember
from app.services.audit import record_audit
from app.services.contracts import engine
from app.services.contracts.ledger import active_contracts, record_proposals, write_contract
from app.services.contracts.overrides import override_alert, refuse_rule_breaks
from app.services.contracts.schemas import ContractType, Proposal, RuleSpec
from app.services.contracts.validator import Proposed
from app.services.dag.branches import is_main, lock_branch, main_branch
from app.services.realtime.hub import hub

router = APIRouter(tags=["contracts"])


class ContractIn(Proposal):
    action: Literal["define", "remove"] = "define"  # type: ignore[assignment]
    owner_domain: DomainRole | None = None


class ContractOut(Out):
    id: uuid.UUID
    contract_type: ContractType
    contract_key: str
    schema_json: dict[str, Any]
    version: int
    owner_branch_id: uuid.UUID | None
    owner_domain: DomainRole
    status: Literal["active", "superseded"]
    superseded_by_id: uuid.UUID | None
    created_at: datetime


class ProposalOut(Out):
    contract_type: ContractType
    contract_key: str
    action: Literal["define", "use", "remove"]
    schema_json: dict[str, Any]


class InvariantIn(In):
    rule_key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,119}$")]
    severity: Literal["blocker", "warning"] = "blocker"
    statement: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    rule_spec: RuleSpec
    status: Literal["active", "disabled"] = "active"


class InvariantOut(Out):
    id: uuid.UUID
    rule_key: str
    severity: Literal["blocker", "warning"]
    statement: str
    rule_spec: dict[str, Any]
    owner_domain: DomainRole
    status: Literal["active", "disabled"]
    created_at: datetime


class AlertOut(Out):
    id: uuid.UUID
    source_branch_id: uuid.UUID
    source_branch_title: str
    source_domain: DomainRole
    source_run_id: uuid.UUID | None
    affected_branch_ids: list[uuid.UUID]
    alert_type: str
    severity: Literal["blocker", "warning", "info"]
    contract_key: str | None
    invariant_rule_key: str | None
    diff_payload: dict[str, Any]
    message: str
    status: Literal["open", "resolved", "overridden"]
    overridden_by_id: uuid.UUID | None
    override_reason: str | None
    created_at: datetime


class OverrideIn(In):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


# --- contracts on main ---------------------------------------------------------------------------


@router.get("/workspaces/{workspace_id}/contracts", response_model=Page[ContractOut])
async def list_contracts(
    workspace_id: uuid.UUID,
    status: Literal["active", "superseded"] | None = "active",
    contract_type: ContractType | None = None,
    contract_key: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[ContractOut]:
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = select(Contract).where(Contract.workspace_id == workspace_id)
    if status:
        stmt = stmt.where(Contract.status == status)
    if contract_type:
        stmt = stmt.where(Contract.contract_type == contract_type)
    if contract_key:
        stmt = stmt.where(Contract.contract_key == contract_key)
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, Contract, cursor, limit))), limit)
    return Page(items=[ContractOut.model_validate(r) for r in rows], next_cursor=next_cursor)


@router.post("/workspaces/{workspace_id}/contracts", response_model=ContractOut | None, status_code=201)
async def write_main_contract(
    workspace_id: uuid.UUID,
    body: ContractIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Contract | None:
    """Editors may add a contract. Changing or removing one that others rely on needs an owner or admin."""
    member = await require_member(db, workspace_id, user.id, "editor")
    await lock_branch(db, (await main_branch(db, workspace_id)).id)  # one writer of main's ledger at a time
    active = await active_contracts(db, workspace_id, lock=True)
    current = active.get((body.contract_type, body.contract_key))
    if current is None and body.action == "remove":
        raise not_found("Contract")
    if current is not None and not has_role(member, "admin"):
        raise forbidden(
            "Only an owner or admin can change a contract on main. Propose it on a branch instead."
        )
    if current is not None and body.action == "define" and current.schema_json == body.schema_json:
        return current
    await refuse_rule_breaks(
        db,
        workspace_id,
        Proposed(body.contract_type, body.contract_key, body.action, body.schema_json),
    )
    contract = await write_contract(
        db,
        workspace_id,
        contract_type=body.contract_type,
        contract_key=body.contract_key,
        schema=None if body.action == "remove" else body.schema_json,
        current=current,
        owner_domain=body.owner_domain or (current.owner_domain if current else member.domain_role),
    )
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="contract.removed" if contract is None else "contract.written",
        target_type="contract",
        target_id=(contract or current).id,  # type: ignore[union-attr]
        payload={"contract_key": body.contract_key, "version": contract.version if contract else None},
    )
    await db.commit()
    await hub.broadcast(workspace_id, "contract_updated", {"contract_keys": [body.contract_key]})
    await engine.recheck_dependents(workspace_id, [body.contract_key])
    return contract


# --- a branch's own proposals --------------------------------------------------------------------


async def _writable(db: AsyncSession, branch_id: uuid.UUID, user: User) -> Branch:
    branch, _ = await require_branch(db, branch_id, user.id, "editor")
    if is_main(branch):
        raise AppError(409, "MAIN_IS_PROTECTED", "main changes through a merge, not directly")
    require_writable(branch)
    return branch


async def _proposals(db: AsyncSession, branch_id: uuid.UUID) -> list[BranchContract]:
    stmt = select(BranchContract).where(BranchContract.branch_id == branch_id)
    return list(await db.scalars(stmt.order_by(BranchContract.contract_type, BranchContract.contract_key)))


@router.get("/branches/{branch_id}/contracts", response_model=list[ProposalOut])
async def list_proposals(
    branch_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> list[BranchContract]:
    """What this branch defines, relies on or removes. One row per contract."""
    await require_branch(db, branch_id, user.id)
    return await _proposals(db, branch_id)


@router.put("/branches/{branch_id}/contracts", response_model=list[ProposalOut])
async def propose_contract(
    branch_id: uuid.UUID,
    body: Proposal,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> list[BranchContract]:
    await _writable(db, branch_id, user)
    branch = await lock_branch(db, branch_id)
    require_writable(branch)
    await record_proposals(db, branch, [body])
    result = await engine.check_branch(db, branch_id)
    rows = await _proposals(db, branch_id)
    await db.commit()
    await engine.announce(result)
    return rows


@router.delete("/branches/{branch_id}/contracts", response_model=list[ProposalOut])
async def withdraw_proposal(
    branch_id: uuid.UUID,
    contract_type: ContractType,
    contract_key: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> list[BranchContract]:
    """Back to what main says about this contract. Its alerts resolve themselves."""
    await _writable(db, branch_id, user)
    branch = await lock_branch(db, branch_id)
    require_writable(branch)
    row = await db.scalar(
        select(BranchContract).where(
            BranchContract.branch_id == branch_id,
            BranchContract.contract_type == contract_type,
            BranchContract.contract_key == contract_key,
        )
    )
    if row is None:
        raise not_found("Contract")
    await db.delete(row)
    await db.flush()
    result = await engine.check_branch(db, branch_id)
    rows = await _proposals(db, branch_id)
    await db.commit()
    await engine.announce(result)
    return rows


# --- security rules ------------------------------------------------------------------------------


@router.get("/workspaces/{workspace_id}/security-invariants", response_model=Page[InvariantOut])
async def list_invariants(
    workspace_id: uuid.UUID,
    status: Literal["active", "disabled"] | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[InvariantOut]:
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = select(SecurityInvariant).where(SecurityInvariant.workspace_id == workspace_id)
    if status:
        stmt = stmt.where(SecurityInvariant.status == status)
    rows, next_cursor = split_page(
        list(await db.scalars(paginate(stmt, SecurityInvariant, cursor, limit))), limit
    )
    return Page(items=[InvariantOut.model_validate(r) for r in rows], next_cursor=next_cursor)


def _require_rule_author(member: WorkspaceMember, current: SecurityInvariant | None) -> None:
    if has_role(member, "admin"):
        return
    if member.domain_role != "security" or not has_role(member, "editor"):
        raise forbidden("Only an owner, an admin or the security team can write security rules")
    if current is not None and current.severity == "blocker":
        # Editing a blocking rule away would be an override without a reason.
        raise forbidden("Only an owner or admin can change a blocking rule")


@router.post("/workspaces/{workspace_id}/security-invariants", response_model=InvariantOut, status_code=201)
async def write_invariant(
    workspace_id: uuid.UUID,
    body: InvariantIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> SecurityInvariant:
    """Adds a rule, or replaces the one with the same key. Every open branch is checked against it now."""
    member = await require_member(db, workspace_id, user.id, "editor")
    current = await db.scalar(
        select(SecurityInvariant)
        .where(SecurityInvariant.workspace_id == workspace_id, SecurityInvariant.rule_key == body.rule_key)
        .with_for_update()
    )
    _require_rule_author(member, current)
    values = body.model_dump(exclude={"rule_key"})
    stmt = insert(SecurityInvariant).values(
        id=uuid7(), workspace_id=workspace_id, rule_key=body.rule_key, **values
    )
    if current is None:
        # A concurrent insert of the same key gets a conflict instead of a silent overwrite.
        stmt = stmt.on_conflict_do_nothing()
    else:
        stmt = stmt.on_conflict_do_update(index_elements=["workspace_id", "rule_key"], set_=values)
    rule = await db.scalar(stmt.returning(SecurityInvariant).execution_options(populate_existing=True))
    if rule is None:
        raise AppError(409, "RULE_EXISTS", "Someone has just added a rule with this key")
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        action="security_invariant.written",
        target_type="security_invariant",
        target_id=rule.id,
        payload={"rule_key": rule.rule_key, "severity": rule.severity, "status": rule.status},
    )
    await db.commit()
    await hub.broadcast(workspace_id, "contract_updated", {"rule_keys": [rule.rule_key]})
    await engine.recheck_dependents(workspace_id)
    return rule


# --- drift alerts --------------------------------------------------------------------------------


async def _alerts_out(db: AsyncSession, alerts: list[DriftAlert], user_id: uuid.UUID) -> list[AlertOut]:
    ids = {i for a in alerts for i in (a.source_branch_id, *a.affected_branch_ids)}
    visible = {
        b.id: b for b in await db.scalars(select(Branch).where(Branch.id.in_(ids), visible_branches(user_id)))
    }
    return [
        AlertOut.model_validate(
            {
                **{f: getattr(a, f) for f in AlertOut.model_fields if hasattr(DriftAlert, f)},
                "source_branch_title": visible[a.source_branch_id].title,
                "source_domain": visible[a.source_branch_id].domain_role,
                "affected_branch_ids": [i for i in a.affected_branch_ids if i in visible],
            }
        )
        for a in alerts
        if a.source_branch_id in visible
    ]


@router.get("/workspaces/{workspace_id}/drift-alerts", response_model=Page[AlertOut])
async def list_alerts(
    workspace_id: uuid.UUID,
    status: Literal["open", "resolved", "overridden"] | None = None,
    severity: Literal["blocker", "warning", "info"] | None = None,
    branch_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[AlertOut]:
    """Alerts raised by branches you can see. `branch_id`: raised by it, or affecting it."""
    await require_member(db, workspace_id, user.id)
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = (
        select(DriftAlert)
        .join(Branch, Branch.id == DriftAlert.source_branch_id)
        .where(DriftAlert.workspace_id == workspace_id, visible_branches(user.id))
    )
    if status:
        stmt = stmt.where(DriftAlert.status == status)
    if severity:
        stmt = stmt.where(DriftAlert.severity == severity)
    if branch_id:
        await require_branch(db, branch_id, user.id)
        stmt = stmt.where(
            (DriftAlert.source_branch_id == branch_id) | DriftAlert.affected_branch_ids.contains([branch_id])
        )
    rows, next_cursor = split_page(list(await db.scalars(paginate(stmt, DriftAlert, cursor, limit))), limit)
    return Page(items=await _alerts_out(db, rows, user.id), next_cursor=next_cursor)


async def _open_alert(
    db: AsyncSession, alert_id: uuid.UUID, user: User
) -> tuple[DriftAlert, Branch, WorkspaceMember]:
    alert = await db.get(DriftAlert, alert_id)
    if alert is None:
        raise not_found("Alert")
    branch, member = await require_branch(db, alert.source_branch_id, user.id, "editor")
    await lock_branch(db, branch.id)  # the same lock as the checks that open and close alerts
    await db.refresh(alert)
    if alert.status != "open":
        raise AppError(409, "ALREADY_SETTLED", f"This alert is already {alert.status}")
    return alert, branch, member


async def _alert_out(db: AsyncSession, alert: DriftAlert, user: User) -> AlertOut:
    return (await _alerts_out(db, [alert], user.id))[0]


@router.post("/drift-alerts/{alert_id}/resolve", response_model=AlertOut)
async def resolve_alert(
    alert_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> AlertOut:
    """Checks the branch again. An alert whose cause still exists stays open: fix it, or override it."""
    alert, _, _ = await _open_alert(db, alert_id, user)
    result = await engine.check_branch(db, alert.source_branch_id)
    if alert.status == "open" and alert.alert_type == "SEMANTIC_CONFLICT":
        alert.status = "resolved"  # wording: a person's judgement is the check
        result.open.remove(alert)
        result.resolved.append(alert)
    if alert.status == "resolved":
        record_audit(
            db,
            workspace_id=alert.workspace_id,
            actor_id=user.id,
            action="drift_alert.resolved",
            target_type="drift_alert",
            target_id=alert.id,
        )
    await db.commit()
    await engine.announce(result)
    if alert.status == "open":
        raise AppError(
            409,
            "STILL_PRESENT",
            "The branch still has this problem. Fix it first, or override it.",
            {"message": alert.message},
        )
    return await _alert_out(db, alert, user)


@router.post("/drift-alerts/{alert_id}/override", response_model=AlertOut)
async def override(
    alert_id: uuid.UUID,
    body: OverrideIn,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> AlertOut:
    """Lets exactly this change through. The reason goes to the audit log."""
    alert, branch, member = await _open_alert(db, alert_id, user)
    override_alert(db, alert, member, body.reason)
    await db.commit()
    await engine.refresh_gate(branch)
    await engine.announce_alert(branch, alert, "drift_alert_overridden")
    return await _alert_out(db, alert, user)
