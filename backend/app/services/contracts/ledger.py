"""Reads and writes of the contract ledger: what main has agreed, and what each branch proposes."""

import json
import uuid
from collections.abc import Iterable, Sequence
from typing import Any
from xml.sax.saxutils import escape

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.models import Branch, BranchContract, Contract, SecurityInvariant
from app.services.contracts.schemas import Proposal
from app.services.contracts.validator import Proposed, Rule, diff_contract

Key = tuple[str, str]  # (contract_type, contract_key)


async def active_contracts(
    db: AsyncSession, workspace_id: uuid.UUID, *, lock: bool = False
) -> dict[Key, Contract]:
    stmt = (
        select(Contract)
        .where(Contract.workspace_id == workspace_id, Contract.status == "active")
        .order_by(Contract.contract_type, Contract.contract_key)
        .execution_options(populate_existing=True)
    )
    rows = await db.scalars(stmt.with_for_update() if lock else stmt)
    return {(c.contract_type, c.contract_key): c for c in rows}


async def active_rules(db: AsyncSession, workspace_id: uuid.UUID) -> list[Rule]:
    rows = await db.scalars(
        select(SecurityInvariant)
        .where(SecurityInvariant.workspace_id == workspace_id, SecurityInvariant.status == "active")
        .order_by(SecurityInvariant.rule_key)
    )
    return [Rule(r.rule_key, r.severity, r.statement, r.rule_spec) for r in rows]


async def branch_proposals(db: AsyncSession, branch_id: uuid.UUID) -> list[Proposed]:
    rows = await db.scalars(
        select(BranchContract)
        .where(BranchContract.branch_id == branch_id)
        .order_by(BranchContract.contract_type, BranchContract.contract_key)
        .execution_options(populate_existing=True)
    )
    return [Proposed(r.contract_type, r.contract_key, r.action, r.schema_json) for r in rows]


async def record_proposals(
    db: AsyncSession, branch: Branch, proposals: Iterable[Proposal], *, only_new: bool = False
) -> None:
    """Updates the branch's working copy. The last word on a key wins."""
    for proposal in proposals:
        values: dict[str, Any] = {"action": proposal.action, "schema_json": proposal.schema_json}
        stmt = insert(BranchContract).values(
            id=uuid7(),
            workspace_id=branch.workspace_id,
            branch_id=branch.id,
            contract_type=proposal.contract_type,
            contract_key=proposal.contract_key,
            **values,
        )
        target = ["branch_id", "contract_type", "contract_key"]
        await db.execute(
            stmt.on_conflict_do_nothing(index_elements=target)
            if only_new
            else stmt.on_conflict_do_update(index_elements=target, set_=values)
        )


def planned_changes(proposals: Sequence[Proposed], active: dict[Key, Contract]) -> list[dict[str, Any]]:
    """What merging a branch would do to the ledger. Shown to the reviewer, then applied as shown."""
    changes = []
    for p in proposals:
        current = active.get((p.contract_type, p.contract_key))
        if p.action == "use" or (p.action == "remove" and current is None):
            continue
        if current is not None and p.action == "define" and current.schema_json == p.schema:
            continue
        details = (
            diff_contract(p.contract_type, current.schema_json, p.schema) if current and p.schema else []
        )
        changes.append(
            {
                "contract_type": p.contract_type,
                "contract_key": p.contract_key,
                "action": "remove" if p.action == "remove" else "change" if current else "add",
                "before": current.schema_json if current else None,
                "after": None if p.action == "remove" else p.schema,
                "base_version": current.version if current else None,
                "changes": [c.as_dict() for c in details],
            }
        )
    return changes


async def write_contract(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    contract_type: str,
    contract_key: str,
    schema: dict[str, Any] | None,
    current: Contract | None,
    owner_domain: str,
    owner_branch_id: uuid.UUID | None = None,
    merge_request_id: uuid.UUID | None = None,
) -> Contract | None:
    """Adds, replaces or (schema=None) retires a contract. Old versions stay in the ledger."""
    if current is not None:
        current.status = "superseded"
        current.retired_by_merge_id = merge_request_id
        await db.flush()  # the partial unique index allows one active row per key
    if schema is None:
        return None
    contract = Contract(
        id=uuid7(),
        workspace_id=workspace_id,
        contract_type=contract_type,
        contract_key=contract_key,
        schema_json=schema,
        version=await _next_version(db, workspace_id, contract_type, contract_key),
        owner_branch_id=owner_branch_id,
        owner_domain=owner_domain,
        merge_request_id=merge_request_id,
    )
    db.add(contract)
    await db.flush()
    if current is not None:
        current.superseded_by_id = contract.id
        await db.flush()
    return contract


async def _next_version(db: AsyncSession, workspace_id: uuid.UUID, contract_type: str, key: str) -> int:
    """Counts every version ever recorded, so a number is not reused after a revert or a removal."""
    last = await db.scalar(
        select(Contract.version)
        .where(
            Contract.workspace_id == workspace_id,
            Contract.contract_type == contract_type,
            Contract.contract_key == key,
        )
        .order_by(Contract.version.desc())
        .limit(1)
    )
    return (last or 0) + 1


def describe_changes(changes: Sequence[dict[str, Any]]) -> str:
    """The short contract diff that goes on main's commit card."""
    lines = []
    for change in changes:
        key = change["contract_key"]
        if change["action"] == "add":
            lines.append(f"- {key}: new")
        elif change["action"] == "remove":
            lines.append(f"- {key}: removed")
        else:
            details = "; ".join(c["text"] for c in change["changes"]) or "updated"
            lines.append(f"- {key}: {details}")
    return "\n".join(lines)


async def bundle(db: AsyncSession, workspace_id: uuid.UUID) -> dict[str, Any]:
    """Active contracts and rules, compact and in a fixed order. Used by the prompt and by external agents."""
    contracts = await active_contracts(db, workspace_id)
    return {
        "contracts": [
            {
                "contract_type": c.contract_type,
                "contract_key": c.contract_key,
                "version": c.version,
                "owner_domain": c.owner_domain,
                "schema": c.schema_json,
            }
            for c in contracts.values()
        ],
        "security_invariants": [
            {"rule_key": r.rule_key, "severity": r.severity, "statement": r.statement, "rule_spec": r.spec}
            for r in await active_rules(db, workspace_id)
        ],
    }


async def prompt_context(db: AsyncSession, workspace_id: uuid.UUID) -> str:
    """Prompt layer 2. Byte-identical until a contract or a rule changes."""
    data = await bundle(db, workspace_id)
    parts = []
    for tag, items in (
        ("contracts", data["contracts"]),
        ("security_invariants", data["security_invariants"]),
    ):
        if items:
            lines = "\n".join(
                escape(json.dumps(i, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
                for i in items
            )
            parts.append(f"<{tag}>\n{lines}\n</{tag}>")
    return "\n\n".join(parts)


async def undo_merge(db: AsyncSession, workspace_id: uuid.UUID, merge_request_id: uuid.UUID) -> list[str]:
    """Puts back what a merge changed, except where the ledger has moved on since. Returns the keys."""
    active = await active_contracts(db, workspace_id, lock=True)
    retired = await db.scalars(
        select(Contract).where(
            Contract.workspace_id == workspace_id, Contract.retired_by_merge_id == merge_request_id
        )
    )
    before = {(c.contract_type, c.contract_key): c for c in retired}
    added = {k for k, c in active.items() if c.merge_request_id == merge_request_id}
    restored = []
    for key in sorted(added | {k for k in before if k not in active}):
        if key in added:
            active[key].status = "superseded"
            await db.flush()
        if old := before.get(key):
            old.status, old.superseded_by_id, old.retired_by_merge_id = "active", None, None
            await db.flush()
            if key in added:
                active[key].superseded_by_id = old.id
        restored.append(key[1])
    await db.flush()
    return restored
