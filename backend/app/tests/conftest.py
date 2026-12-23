"""Tests run against real Postgres and a real uvicorn server, so streaming, disconnects, WebSockets and
row locks behave as they do in production."""

import asyncio
import base64
import os
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

os.environ.update(
    ENV="local",
    DEV_AUTH_BYPASS="true",
    CLERK_ENABLED="false",
    ADMIN_API_SECRET="test-admin-secret",
    LLM_PROVIDER="mock",
    MOCK_TOKEN_DELAY_MS="0",
    MOCK_STEP_DELAY_MS="0",
    SENTRY_DSN="",
    KEY_VAULT_MASTER_KEY=base64.b64encode(b"k" * 32).decode(),
    KEY_VAULT_KEY_VERSION="1",
    MAX_WORKSPACES_PER_USER="100000",
    DATABASE_URL=os.environ.get(
        "TEST_DATABASE_URL", "postgresql+asyncpg://cowo:cowo@localhost:5432/cowo_test"
    ),
)

import httpx
import pytest
import uvicorn
from alembic.config import Config
from sqlalchemy import text

from alembic import command
from app.core.config import REPO_ROOT, get_settings
from app.db.session import get_engine
from app.main import app

ADMIN = {"X-Admin-Secret": "test-admin-secret"}


@pytest.fixture(scope="session", autouse=True)
async def server() -> AsyncIterator[str]:
    async with get_engine().begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    config = Config(str(REPO_ROOT / "backend" / "alembic.ini"))
    await asyncio.to_thread(command.upgrade, config, "head")

    instance = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(instance.serve())
    while not instance.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    port = instance.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    await task


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):
    """Override settings for one test: `settings(llm_provider="free_chain")`."""
    current = get_settings()

    def override(**values):
        for key, value in values.items():
            monkeypatch.setattr(current, key, value)
        return current

    return override


@pytest.fixture
def free_chain(settings):
    from pydantic import SecretStr

    return settings(
        llm_provider="free_chain",
        gemini_api_key=SecretStr("g"),
        groq_api_key=SecretStr("q"),
        openrouter_api_key=SecretStr("o"),
        llm_max_retries=1,
        demo_user_rpm=1000,
    )


class Api:
    """A client signed in as one demo user."""

    def __init__(self, base: str, name: str):
        self.name = name
        self.email = f"{name}@demo.local"
        self.base = base
        self.http = httpx.AsyncClient(
            base_url=f"{base}/api/v1", headers={"X-Dev-User": self.email}, timeout=30, trust_env=False
        )

    async def call(self, method: str, path: str, expect: int = 200, *, key: str | None = None, **kwargs):
        headers = kwargs.pop("headers", {})
        if method == "POST":
            headers = {"Idempotency-Key": key or str(uuid.uuid4()), **headers}
        response = await self.http.request(method, path, headers=headers, **kwargs)
        assert response.status_code == expect, f"{method} {path}: {response.status_code} {response.text}"
        return response.json()

    async def get(self, path: str, expect: int = 200, **kw):
        return await self.call("GET", path, expect, **kw)

    async def post(self, path: str, json=None, expect: int = 200, **kw):
        return await self.call("POST", path, expect, json=json, **kw)

    async def patch(self, path: str, json=None, expect: int = 200, **kw):
        return await self.call("PATCH", path, expect, json=json, **kw)

    async def delete(self, path: str, expect: int = 200, **kw):
        return await self.call("DELETE", path, expect, **kw)


@pytest.fixture
async def users(server: str) -> AsyncIterator[SimpleNamespace]:
    clients = {name: Api(server, name) for name in ("alice", "bob", "priya", "sam")}
    for client in clients.values():
        client.id = (await client.get("/me"))["id"]
    yield SimpleNamespace(**clients)
    for client in clients.values():
        await client.http.aclose()


@pytest.fixture
async def ws(users: SimpleNamespace) -> SimpleNamespace:
    """A fresh workspace owned by Alice, with the same roles and teams as the demo."""
    detail = await users.alice.post("/workspaces", {"name": "Test"}, 201)
    workspace = detail["workspace"]
    await users.alice.patch(
        f"/workspaces/{workspace['id']}/members/{users.alice.id}", {"domain_role": "frontend"}
    )
    for name, role, domain in (
        ("bob", "editor", "backend"),
        ("priya", "editor", "security"),
        ("sam", "viewer", "general"),
    ):
        await users.alice.post(
            f"/workspaces/{workspace['id']}/members/invite",
            {"email": f"{name}@demo.local", "role": role, "domain_role": domain},
            201,
        )
    return SimpleNamespace(
        id=workspace["id"], main=workspace["main_branch_id"], path=f"/workspaces/{workspace['id']}"
    )
