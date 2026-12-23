import hmac
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import Out
from app.core.auth import current_user
from app.core.config import get_settings
from app.core.errors import forbidden
from app.core.idempotency import STREAM_LEASE, Idempotent, idempotency_key
from app.core.rbac import require_member
from app.db.session import get_db, session_scope
from app.models import User
from app.seeds.seed_demo_login import FIX, GOAL, seed_login_demo
from app.services.agent_runner import control
from app.services.agent_runner.control import Actor, close_branch_runs
from app.services.contracts import engine
from app.services.realtime.hub import hub

router = APIRouter(tags=["demo"])


class DemoOut(Out):
    frontend_branch_id: uuid.UUID
    backend_branch_id: uuid.UUID
    security_branch_id: uuid.UUID
    goal: str
    fix: str  # what to steer with once the run is stopped
    run_id: uuid.UUID | None  # None with a real model: then a person starts the run


def _allowed_here(x_admin_secret: str | None = Header(default=None)) -> None:
    settings = get_settings()
    secret = settings.admin_api_secret.get_secret_value()
    if settings.env != "local" and not (
        secret and hmac.compare_digest((x_admin_secret or "").encode(), secret.encode())
    ):
        raise forbidden("Outside local development this needs the admin secret")


@router.post(
    "/admin/workspaces/{workspace_id}/seed-login-demo",
    response_model=DemoOut,
    dependencies=[Depends(_allowed_here)],
)
async def seed_login(
    workspace_id: uuid.UUID,
    key: str = Depends(idempotency_key),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Loads the scenario. With the mock model it also starts the backend agent."""
    await require_member(db, workspace_id, user.id, "admin")
    idempotent = Idempotent(db, str(user.id), key, workspace_id, "seed-login-demo", {})
    if stored := await idempotent.claim(STREAM_LEASE):
        return stored[1]
    demo, put_away = await seed_login_demo(db, workspace_id, user.id)
    await db.commit()
    for branch_id in put_away:
        await close_branch_runs(branch_id, "BRANCH_CLOSED")
        await engine.recheck(branch_id)
    for branch in (demo.frontend, demo.backend, demo.security):
        await engine.recheck(branch.id)
        await hub.branch_event(branch, "branch_created")
    await hub.broadcast(workspace_id, "contract_updated", {})
    run_id = None
    if get_settings().llm_provider == "mock":
        async with session_scope() as fresh:
            driver = await fresh.get_one(User, demo.driver_id)
            member = await require_member(fresh, workspace_id, driver.id, "editor")
        _, body = await control.start(
            demo.backend, Actor(driver, member), goal=GOAL, max_steps=12, key=f"{key}:run"
        )
        run_id = body.get("run_id") or body.get("error", {}).get("details", {}).get("run_id")
    out = DemoOut(
        frontend_branch_id=demo.frontend.id,
        backend_branch_id=demo.backend.id,
        security_branch_id=demo.security.id,
        goal=GOAL,
        fix=FIX,
        run_id=run_id,
    )
    await idempotent.complete(200, out.model_dump(mode="json"))
    await db.commit()
    return out
