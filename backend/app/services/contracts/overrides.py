"""Letting a change through on purpose: overriding an alert, or accepting a new contract on main."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, forbidden
from app.core.rbac import has_role
from app.models import Branch, DriftAlert, WorkspaceMember
from app.services.audit import record_audit
from app.services.contracts.ledger import active_contracts, active_rules, branch_proposals, write_contract
from app.services.contracts.validator import Proposed, check_rules


def may_override(member: WorkspaceMember, alert: DriftAlert) -> bool:
    """Owners and admins always. The security team too, except for breaking its own rules: a blocking
    security rule needs an owner or admin, whatever the workspace lets editors approve."""
    if has_role(member, "admin"):
        return True
    if alert.alert_type == "SECURITY_INVARIANT_VIOLATION" and alert.severity == "blocker":
        return False
    return member.domain_role == "security" and has_role(member, "editor")


def override_alert(db: AsyncSession, alert: DriftAlert, member: WorkspaceMember, reason: str) -> None:
    if not may_override(member, alert):
        raise forbidden("Only an owner, an admin or the security team can override this")
    if not reason.strip():
        raise AppError(422, "REASON_REQUIRED", "Write down why this is safe to override")
    alert.status, alert.overridden_by_id, alert.override_reason = "overridden", member.user_id, reason.strip()
    record_audit(
        db,
        workspace_id=alert.workspace_id,
        actor_id=member.user_id,
        action="drift_alert.overridden",
        target_type="drift_alert",
        target_id=alert.id,
        payload={
            "alert_type": alert.alert_type,
            "severity": alert.severity,
            "contract_key": alert.contract_key,
            "invariant_rule_key": alert.invariant_rule_key,
            "override_reason": reason.strip(),
        },
    )


async def refuse_rule_breaks(db: AsyncSession, workspace_id: uuid.UUID, proposal: Proposed) -> None:
    """main never records a contract that breaks a blocking security rule."""
    broken = [
        f for f in check_rules(proposal, await active_rules(db, workspace_id)) if f.severity == "blocker"
    ]
    if broken:
        raise AppError(
            409,
            "SECURITY_INVARIANT_VIOLATION",
            broken[0].message,
            {"violations": [f.as_dict() for f in broken]},
        )


async def accept_contracts(
    db: AsyncSession, branch: Branch, member: WorkspaceMember, *, reason: str
) -> list[str]:
    """Moves main to this branch's version of every contract it changes. Security rules still apply."""
    if not has_role(member, "admin"):
        raise forbidden("Only an owner or admin can change a contract on main")
    active = await active_contracts(db, branch.workspace_id, lock=True)
    changed = []
    for proposal in await branch_proposals(db, branch.id):
        current = active.get((proposal.contract_type, proposal.contract_key))
        removing = proposal.action == "remove"
        if (
            proposal.action == "use"
            or current is None
            or (not removing and current.schema_json == proposal.schema)
        ):
            continue
        await refuse_rule_breaks(db, branch.workspace_id, proposal)
        await write_contract(
            db,
            branch.workspace_id,
            contract_type=proposal.contract_type,
            contract_key=proposal.contract_key,
            schema=None if removing else proposal.schema,
            current=current,
            owner_domain=current.owner_domain,
            owner_branch_id=branch.id,
        )
        changed.append(proposal.contract_key)
    if changed:
        record_audit(
            db,
            workspace_id=branch.workspace_id,
            actor_id=member.user_id,
            action="contract.accepted",
            target_type="branch",
            target_id=branch.id,
            payload={"contract_keys": changed, "reason": reason},
        )
    return changed
