"""Runs the validator for a branch and keeps its drift alerts in step with reality.

An alert is open for as long as its cause exists: checking again after a fix resolves it, and an override
covers exactly the change it was given for, nothing else.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import session_scope
from app.models import Branch, BranchContract, DriftAlert, Workspace, WorkspaceArtifact
from app.services.contracts.ledger import active_contracts, active_rules, branch_proposals
from app.services.contracts.validator import (
    Finding,
    Proposed,
    Rule,
    check_change,
    check_env,
    check_path,
    check_rules,
    check_use,
)
from app.services.dag.branches import is_main, lock_branch
from app.services.merge.gate import refresh_gate
from app.services.realtime.hub import hub

OPEN_BRANCH = ("active", "open_pr")
SEVERITY_ORDER = {"blocker": 0, "warning": 1, "info": 2}


@dataclass
class CheckResult:
    branch: Branch
    open: list[DriftAlert] = field(default_factory=list)
    created: list[DriftAlert] = field(default_factory=list)
    resolved: list[DriftAlert] = field(default_factory=list)

    @property
    def blockers(self) -> list[DriftAlert]:
        return [a for a in self.open if a.severity == "blocker"]


def evaluate(
    proposals: Sequence[Proposed], active: dict[tuple[str, str], dict[str, Any]], rules: Sequence[Rule]
) -> list[Finding]:
    """The whole contract check, as a pure function."""
    findings = []
    for proposal in proposals:
        current = active.get((proposal.contract_type, proposal.contract_key))
        check = check_use if proposal.action == "use" else check_change
        findings += check(proposal, current)
        findings += check_rules(proposal, rules)
    known = [key for kind, key in active if kind == "env_var"]
    return findings + check_env(proposals, known)


async def foreign_paths(db: AsyncSession, branch: Branch) -> dict[str, list[str]]:
    """Paths claimed by other open team branches. Private branches claim nothing others could notice."""
    rows = await db.scalars(
        select(Branch).where(
            Branch.workspace_id == branch.workspace_id,
            Branch.id != branch.id,
            Branch.status.in_(OPEN_BRANCH),
            Branch.deleted_at.is_(None),
            Branch.visibility == "team",
            Branch.owned_paths != [],
        )
    )
    claimed: dict[str, list[str]] = {}
    for row in rows:
        claimed.setdefault(row.domain_role, []).extend(row.owned_paths)
    return claimed


async def path_finding(db: AsyncSession, branch: Branch, path: str) -> Finding | None:
    workspace = await db.get_one(Workspace, branch.workspace_id)
    if not workspace.enforce_path_ownership:
        return None
    return check_path(path, branch.owned_paths, await foreign_paths(db, branch), branch.domain_role)


async def _findings(db: AsyncSession, branch: Branch) -> list[Finding]:
    proposals = await branch_proposals(db, branch.id)
    active = await active_contracts(db, branch.workspace_id)
    findings = evaluate(
        proposals, {k: c.schema_json for k, c in active.items()}, await active_rules(db, branch.workspace_id)
    )
    workspace = await db.get_one(Workspace, branch.workspace_id)
    if workspace.enforce_path_ownership:
        others = await foreign_paths(db, branch)
        paths = await db.scalars(
            select(WorkspaceArtifact.file_path)
            .where(WorkspaceArtifact.branch_id == branch.id, WorkspaceArtifact.is_merged.is_(False))
            .order_by(WorkspaceArtifact.file_path)
        )
        findings += [f for p in paths if (f := check_path(p, branch.owned_paths, others, branch.domain_role))]
    return findings


async def _affected(db: AsyncSession, branch: Branch, finding: Finding) -> list[uuid.UUID]:
    """Every other open branch that relies on the contract, or whose team owns what is at stake."""
    domains = {"security"} if finding.alert_type == "SECURITY_INVARIANT_VIOLATION" else set()
    if owner := finding.diff.get("owned_by"):
        domains.add(owner)
    conditions = []
    if finding.contract_key:
        owners = [
            c.owner_domain
            for (_, key), c in (await active_contracts(db, branch.workspace_id)).items()
            if key == finding.contract_key and c.owner_domain != "general"
        ]
        domains.update(owners)
        conditions.append(
            Branch.id.in_(
                select(BranchContract.branch_id).where(
                    BranchContract.workspace_id == branch.workspace_id,
                    BranchContract.contract_key == finding.contract_key,
                )
            )
        )
    if domains:
        conditions.append(Branch.domain_role.in_(domains))
    if not conditions:
        return []
    rows = await db.scalars(
        select(Branch.id)
        .where(
            Branch.workspace_id == branch.workspace_id,
            Branch.id != branch.id,
            Branch.parent_branch_id.is_not(None),
            Branch.status.in_(OPEN_BRANCH),
            Branch.deleted_at.is_(None),
            or_(*conditions),
        )
        .order_by(Branch.id)
    )
    return list(rows)


async def raise_alert(
    db: AsyncSession,
    branch: Branch,
    finding: Finding,
    *,
    run_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
) -> DriftAlert:
    alert = DriftAlert(
        workspace_id=branch.workspace_id,
        source_branch_id=branch.id,
        source_run_id=run_id,
        source_step_id=step_id,
        affected_branch_ids=await _affected(db, branch, finding),
        alert_type=finding.alert_type,
        severity=finding.severity,
        contract_key=finding.contract_key,
        invariant_rule_key=finding.rule_key,
        fingerprint=finding.fingerprint,
        diff_payload=finding.diff,
        message=finding.message,
    )
    db.add(alert)
    await db.flush()
    return alert


async def live_alerts(db: AsyncSession, branch_id: uuid.UUID) -> list[DriftAlert]:
    return list(
        await db.scalars(
            select(DriftAlert)
            .where(DriftAlert.source_branch_id == branch_id, DriftAlert.status.in_(("open", "overridden")))
            .order_by(DriftAlert.created_at, DriftAlert.id)
            .execution_options(populate_existing=True)
        )
    )


async def check_branch(
    db: AsyncSession,
    branch_id: uuid.UUID,
    *,
    run_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
    semantic: Sequence[Finding] | None = None,
) -> CheckResult:
    """Deterministic and free. Runs in the caller's transaction, under the branch lock, which keeps two
    checks of one branch from raising the same alert twice.

    `semantic`: the latest findings of the model check. None means it did not run, so its alerts stay.
    """
    branch = await lock_branch(db, branch_id)
    result = CheckResult(branch)
    if is_main(branch):
        return result
    if branch.status not in OPEN_BRANCH:
        # Merged or archived: nothing left to fix. Overrides stay on record, and still hold after a revert.
        for alert in await live_alerts(db, branch.id):
            if alert.status == "open":
                alert.status = "resolved"
                result.resolved.append(alert)
        await db.flush()
        return result
    findings = await _findings(db, branch) + list(semantic or [])
    wanted = {f.fingerprint: f for f in findings}
    for alert in await live_alerts(db, branch.id):
        if alert.fingerprint in wanted:
            finding = wanted.pop(alert.fingerprint)
            alert.affected_branch_ids = await _affected(db, branch, finding)
            if alert.status == "open":
                result.open.append(alert)
        elif alert.alert_type != "SEMANTIC_CONFLICT" or semantic is not None:
            if alert.status == "open":
                result.resolved.append(alert)
            # A withdrawn change also ends its override: proposing it again needs a new decision.
            alert.status = "resolved"
    for finding in wanted.values():
        alert = await raise_alert(db, branch, finding, run_id=run_id, step_id=step_id)
        result.created.append(alert)
        result.open.append(alert)
    result.open.sort(key=lambda a: (SEVERITY_ORDER[a.severity], str(a.contract_key), a.fingerprint))
    await db.flush()
    return result


async def announce(result: CheckResult) -> None:
    """Call after the commit: tells the team, and opens or closes the branch's merge gate."""
    await refresh_gate(result.branch)
    for name, alerts in (("drift_alert_created", result.created), ("drift_alert_resolved", result.resolved)):
        for alert in alerts:
            await announce_alert(result.branch, alert, name)


async def announce_alert(branch: Branch, alert: DriftAlert, event: str) -> None:
    """Teammates learn which team branches are affected. The owner of an affected private branch is told
    separately, so nobody else can tell that the branch exists."""
    data = {"alert_id": str(alert.id), "alert_type": alert.alert_type, "severity": alert.severity}
    async with session_scope() as db:
        affected = list(await db.scalars(select(Branch).where(Branch.id.in_(alert.affected_branch_ids))))
    team = [str(b.id) for b in affected if b.visibility == "team"]
    await hub.branch_event(branch, event, {**data, "affected_branch_ids": team})
    if branch.visibility == "private":
        return
    for private in (b for b in affected if b.visibility == "private"):
        await hub.branch_event(private, event, {**data, "affected_branch_ids": [str(private.id)]})


async def recheck(branch_id: uuid.UUID) -> CheckResult:
    """The check in a transaction of its own, announced."""
    async with session_scope() as db:  # one branch lock at a time
        result = await check_branch(db, branch_id)
        await db.commit()
    await announce(result)
    return result


async def recheck_dependents(
    workspace_id: uuid.UUID, keys: Iterable[str] | None = None, *, skip: uuid.UUID | None = None
) -> None:
    """After main's contracts or rules change: check every open branch that touches them. None: all."""
    stmt = (
        select(BranchContract.branch_id)
        .join(Branch, Branch.id == BranchContract.branch_id)
        .where(BranchContract.workspace_id == workspace_id, Branch.status.in_(OPEN_BRANCH))
        .distinct()
    )
    if keys is not None:
        stmt = stmt.where(BranchContract.contract_key.in_(set(keys)))
    async with session_scope() as db:
        branch_ids = sorted(await db.scalars(stmt))
    for branch_id in branch_ids:
        if branch_id != skip:
            await recheck(branch_id)


def conflict_findings(report: Sequence[dict[str, Any]]) -> list[Finding]:
    """From judged pairs of statements. Contradictions warn and unclear pairs inform, but neither blocks:
    a person decides about wording."""
    findings = []
    for item in report:
        severity = {"CONTRADICTION": "warning", "AMBIGUITY": "info"}.get(item["classification"])
        if severity is None or item["decision_id"] is None:
            continue
        proposed, existing = item["proposed_statement"], item["existing_statement"]
        diff = {
            "kind": item["classification"].lower(),
            "path": item["topic_key"],
            "expected": existing,
            "proposed": proposed,
        }
        verb = "contradicts" if severity == "warning" else "may not fit"
        message = f"[{item['topic_key']}] “{proposed}” {verb} the recorded decision “{existing}”"
        findings.append(Finding("SEMANTIC_CONFLICT", severity, message, diff=diff))
    return list({f.fingerprint: f for f in findings}.values())


async def alert_summary(db: AsyncSession, branch: Branch) -> str:
    """Prompt layer 4: open problems on this branch, and changes elsewhere that will affect it."""
    source = select(Branch.id).where(Branch.visibility == "team")
    rows = await db.scalars(
        select(DriftAlert)
        .where(
            DriftAlert.workspace_id == branch.workspace_id,
            DriftAlert.status == "open",
            or_(
                DriftAlert.source_branch_id == branch.id,
                and_(
                    DriftAlert.affected_branch_ids.contains([branch.id]),
                    DriftAlert.source_branch_id.in_(source),
                ),
            ),
        )
        .order_by(DriftAlert.created_at, DriftAlert.id)
        .limit(20)
    )
    lines = [
        f"- [{a.severity}] {a.message}"
        + ("" if a.source_branch_id == branch.id else " (proposed on another branch)")
        for a in rows
    ]
    return "\n".join(lines)
