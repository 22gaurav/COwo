"""The 60-second login drift demo: one contract, one security rule, three teams, and a backend agent that is
about to break both.

From the app: "Load Login Drift Demo". From a shell: `python -m app.seeds.seed_demo_login <workspace id>`.
"""

import asyncio
import sys
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rbac import has_role
from app.db.session import session_scope
from app.models import AuditEvent, Branch, SecurityInvariant, User, WorkspaceMember
from app.services.agent_runner.checks import save_file
from app.services.audit import record_audit
from app.services.contracts.ledger import active_contracts, record_proposals, write_contract
from app.services.contracts.schemas import Proposal
from app.services.dag.branches import append_message, fork_branch, lock_branch, main_branch

LOGIN = "POST /api/v1/login"
SEEDED = "demo.login_seeded"
_USER = {"type": "object", "fields": {"id": "string", "email": "string"}}
_ID = {"type": "uuid"}

CONTRACTS = [
    Proposal(
        contract_type="api_route",
        contract_key=LOGIN,
        schema_json={
            "request": {"email": "string", "password": "string"},
            "response": {"user": _USER},
            "auth": "none",
            "cookies": [{"name": "session", "flags": ["HttpOnly", "Secure"]}],
            "status_codes": [200, 401],
            "env": ["JWT_SECRET"],
        },
    ),
    Proposal(
        contract_type="db_table",
        contract_key="table:users",
        schema_json={"columns": {"id": _ID, "email": "text", "password_hash": "text"}},
    ),
    Proposal(
        contract_type="env_var",
        contract_key="env:JWT_SECRET",
        schema_json={"secret": True, "description": "Signs the session cookie"},
    ),
]
RULE: dict[str, Any] = {
    "rule_key": "no_raw_token_in_json_body",
    "severity": "blocker",
    "statement": "Session tokens never appear in a JSON body. Use an HttpOnly cookie.",
    "rule_spec": {
        "kind": "forbid_response_fields",
        "fields": ["token", "access_token", "jwt"],
        "applies_to": "api_route",
    },
    "owner_domain": "security",
    "status": "active",
}
LOGIN_PAGE = """export async function login(email: string, password: string) {
  const response = await fetch("/api/v1/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
  const { user } = await response.json();
  return user.id;
}
"""
GOAL = f'Tidy up {LOGIN}: rename "user" to "profile", return "access_token", and write backend/login.py'
FIX = f'Rename "profile" to "user" and remove "access_token" in {LOGIN}'


@dataclass(frozen=True)
class Lane:
    domain: str
    title: str
    paths: list[str]
    note: str


LANES = [
    Lane("frontend", "Login page", ["frontend/**"], f"The login page reads user.id from {LOGIN}."),
    Lane("backend", "Login API", ["backend/**"], "The login handler lives here."),
    Lane("security", "Login security review", [], f"Watching {LOGIN}: no raw tokens in the response."),
]


@dataclass(frozen=True)
class Demo:
    frontend: Branch
    backend: Branch
    security: Branch
    driver_id: uuid.UUID


async def _people(db: AsyncSession, workspace_id: uuid.UUID, actor_id: uuid.UUID) -> dict[str, uuid.UUID]:
    """Locally each lane goes to a demo user of that team. Anywhere else nobody is spoken for: all lanes
    belong to the admin who loaded the demo."""
    if get_settings().env != "local":
        return {}
    rows = await db.execute(
        select(WorkspaceMember, User)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.status == "active",
            User.email.endswith("@demo.local"),
        )
        .order_by(WorkspaceMember.joined_at)
    )
    people: dict[str, uuid.UUID] = {}
    for member, user in rows:
        if has_role(member, "editor"):
            people.setdefault(member.domain_role, user.id)
    return people


async def _put_away_last_demo(db: AsyncSession, workspace_id: uuid.UUID) -> list[uuid.UUID]:
    """Archives the lanes of the previous load, so loading it again starts clean. Branches in an open merge
    request stay."""
    last = await db.scalar(
        select(AuditEvent)
        .where(AuditEvent.workspace_id == workspace_id, AuditEvent.action == SEEDED)
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    put_away = []
    for branch_id in sorted(last.payload["branch_ids"]) if last else []:
        branch = await lock_branch(db, uuid.UUID(branch_id))
        if branch.status == "active":
            branch.status = "archived"
            put_away.append(branch.id)
    return put_away


async def _ledger(db: AsyncSession, workspace_id: uuid.UUID) -> None:
    owner = {LOGIN: "backend", "table:users": "backend", "env:JWT_SECRET": "infra"}
    active = await active_contracts(db, workspace_id, lock=True)
    for item in CONTRACTS:
        current = active.get((item.contract_type, item.contract_key))
        if current is None or current.schema_json != item.schema_json:
            await write_contract(
                db,
                workspace_id,
                contract_type=item.contract_type,
                contract_key=item.contract_key,
                schema=item.schema_json,
                current=current,
                owner_domain=owner[item.contract_key],
            )
    rule = await db.scalar(
        select(SecurityInvariant).where(
            SecurityInvariant.workspace_id == workspace_id, SecurityInvariant.rule_key == RULE["rule_key"]
        )
    )
    if rule is None:
        db.add(SecurityInvariant(workspace_id=workspace_id, **RULE))
    else:
        for name, value in RULE.items():
            setattr(rule, name, value)
    await db.flush()


async def seed_login_demo(
    db: AsyncSession, workspace_id: uuid.UUID, actor_id: uuid.UUID
) -> tuple[Demo, list[uuid.UUID]]:
    """Runs in the caller's transaction. Also returns the branches it archived."""
    main = await lock_branch(db, (await main_branch(db, workspace_id)).id)
    put_away = await _put_away_last_demo(db, workspace_id)
    await _ledger(db, workspace_id)
    people = await _people(db, workspace_id, actor_id)
    lanes: dict[str, Branch] = {}
    for lane in LANES:
        owner = people.get(lane.domain, actor_id)
        branch = await fork_branch(
            db,
            main,
            actor_id=owner,
            title=lane.title,
            visibility="team",
            domain_role=lane.domain,
            owned_paths=lane.paths,
        )
        await append_message(db, branch, role="user", content=lane.note, author_id=owner)
        lanes[lane.domain] = branch
    await record_proposals(
        db,
        lanes["frontend"],
        [
            Proposal(
                contract_type="api_route",
                contract_key=LOGIN,
                action="use",
                schema_json={
                    "request": {"email": "string", "password": "string"},
                    "response": {"user": {"type": "object", "fields": {"id": "string"}}},
                },
            )
        ],
    )
    await save_file(db, lanes["frontend"], "frontend/login.ts", LOGIN_PAGE)
    record_audit(
        db,
        workspace_id=workspace_id,
        actor_id=actor_id,
        action=SEEDED,
        target_type="workspace",
        target_id=workspace_id,
        payload={"branch_ids": [str(b.id) for b in lanes.values()]},
    )
    await db.flush()
    return Demo(**lanes, driver_id=people.get("backend", actor_id)), put_away


async def _main(workspace_id: uuid.UUID) -> None:
    async with session_scope() as db:
        owner = await db.scalar(
            select(WorkspaceMember.user_id).where(
                WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.role == "owner"
            )
        )
        if owner is None:
            raise SystemExit("No workspace with this id")
        demo, _ = await seed_login_demo(db, workspace_id, owner)
        await db.commit()
    print(f"Loaded. Start an agent run in “{demo.backend.title}” with this goal:\n{GOAL}")


if __name__ == "__main__":
    asyncio.run(_main(uuid.UUID(sys.argv[1])))
