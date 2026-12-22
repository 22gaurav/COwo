import threading
import time
import uuid

import httpx
import jwt
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError
from sqlalchemy import select, text

from app.core import auth
from app.core.config import Settings
from app.core.errors import AppError
from app.core.ids import uuid7
from app.db.session import get_engine, normalize_database_url, session_scope
from app.models import Base, Branch, User, Workspace


def test_uuid7_is_versioned_unique_and_increasing():
    ids: list[uuid.UUID] = []
    lock = threading.Lock()

    def work():
        for _ in range(2000):
            with lock:
                ids.append(uuid7())

    threads = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert ids == sorted(ids) and len(set(ids)) == 8000
    assert all(i.version == 7 and i.variant == uuid.RFC_4122 for i in ids)
    assert abs((ids[-1].int >> 80) - time.time() * 1000) < 5000


@pytest.mark.parametrize(
    "bad",
    [
        {"env": "production", "dev_auth_bypass": True, "admin_api_secret": "x" * 20},
        {"env": "production", "admin_api_secret": "change-me"},
        {"clerk_enabled": True, "dev_auth_bypass": False},
        {"billing_adapter": "stripe"},
        {"stream_max_seconds": 600},
    ],
)
def test_unsafe_settings_refuse_to_boot(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)


def test_database_url_accepts_azure_sslmode():
    url, args = normalize_database_url("postgres://u:p@h.postgres.database.azure.com:5432/db?sslmode=require")
    assert url == "postgresql+asyncpg://u:p@h.postgres.database.azure.com:5432/db"
    assert args == {"ssl": "require"}


async def test_probes(server):
    async with httpx.AsyncClient(base_url=server, trust_env=False) as client:
        for path in ("/healthz", "/readyz", "/api/v1/healthz", "/api/v1/readyz"):
            assert (await client.get(path)).status_code == 200


async def test_models_match_migration():
    async with get_engine().connect() as conn:
        diff = await conn.run_sync(
            lambda c: compare_metadata(
                MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata
            )
        )
    assert diff == []


async def test_circular_fk_is_deferred_and_enforced():
    async with session_scope() as db:
        user = User(email=f"{uuid7()}@x.test", display_name="x")
        db.add(user)
        await db.flush()
        branch_id, workspace_id = uuid7(), uuid7()
        # The workspace points at a branch that does not exist yet; legal until commit.
        db.add(Workspace(id=workspace_id, name="w", main_branch_id=branch_id))
        await db.flush()
        db.add(
            Branch(
                id=branch_id,
                workspace_id=workspace_id,
                title="main",
                owner_id=user.id,
                model_provider="auto",
                model_name="auto",
            )
        )
        await db.commit()
    async with session_scope() as db:
        db.add(Workspace(name="dangling", main_branch_id=uuid7()))
        await db.flush()
        with pytest.raises(Exception, match="fk_workspaces_main_branch_id_branches"):
            await db.commit()


async def test_seed_is_idempotent_and_has_the_four_roles(users):
    from app.db.seed import seed_dev_data

    async with session_scope() as db:
        await seed_dev_data(db)
        assert await db.scalar(text("SELECT count(*) FROM workspaces WHERE name = 'Demo workspace'")) == 1
    demo = next(w for w in await users.sam.get("/workspaces") if w["name"] == "Demo workspace")
    detail = await users.sam.get(f"/workspaces/{demo['id']}")
    assert {m["display_name"]: m["role"] for m in detail["members"]} == {
        "Alice": "owner",
        "Bob": "editor",
        "Priya": "editor",
        "Sam": "viewer",
    }


async def test_auth_and_membership_are_required(users, server):
    async with httpx.AsyncClient(base_url=f"{server}/api/v1", trust_env=False) as anonymous:
        assert (await anonymous.get("/me")).status_code == 401
        assert (await anonymous.get("/me", headers={"X-Dev-User": "nobody@demo.local"})).status_code == 401
    private = await users.bob.post("/workspaces", {"name": "Bob only"}, 201)
    await users.alice.get(f"/workspaces/{private['workspace']['id']}", 403)
    await users.alice.get(f"/workspaces/{uuid7()}", 403)


async def test_role_rules(users, ws):
    await users.bob.post(f"{ws.path}/members/invite", {"email": "new@demo.local"}, 403)
    await users.bob.patch(ws.path, {"name": "nope"}, 403)
    await users.alice.patch(f"{ws.path}/members/{users.alice.id}", {"role": "editor"}, 409)
    await users.alice.delete(f"{ws.path}/members/{users.alice.id}", 409)
    await users.alice.patch(f"{ws.path}/members/{users.bob.id}", {"role": "admin"})
    # An admin manages editors and viewers, never owners or other admins.
    await users.bob.patch(f"{ws.path}/members/{users.sam.id}", {"role": "editor"})
    await users.bob.patch(f"{ws.path}/members/{users.priya.id}", {"role": "admin"}, 403)
    await users.bob.patch(f"{ws.path}/members/{users.alice.id}", {"role": "viewer"}, 403)
    await users.bob.delete(f"{ws.path}/members/{users.alice.id}", 403)


async def test_removed_member_loses_access_at_once_and_can_return(users, ws):
    await users.alice.delete(f"{ws.path}/members/{users.bob.id}")
    await users.bob.get(ws.path, 403)
    detail = await users.alice.get(ws.path)
    assert next(m for m in detail["members"] if m["user_id"] == users.bob.id)["status"] == "removed"
    await users.alice.post(f"{ws.path}/members/invite", {"email": "bob@demo.local", "role": "viewer"}, 201)
    assert (await users.bob.get(ws.path))["my_role"] == "viewer"


async def test_audit_is_admin_only_and_cursor_paginated(users, ws):
    await users.bob.get(f"{ws.path}/audit", 403)
    seen, cursor = [], None
    while True:
        page = await users.alice.get(
            f"{ws.path}/audit", params={"limit": 2, **({"cursor": cursor} if cursor else {})}
        )
        assert len(page["items"]) <= 2
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 4  # created + three invites
    await users.alice.get(f"{ws.path}/audit", 400, params={"cursor": "garbage"})


async def test_clerk_tokens(settings, monkeypatch, server):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    config = settings(
        dev_auth_bypass=False,
        clerk_enabled=True,
        clerk_issuer="https://clerk.test",
        clerk_jwks_url="https://x",
    )

    async def fake_get(self, url, kid):
        return key.public_key()

    monkeypatch.setattr(auth.JwksCache, "get", fake_get)

    def token(signer=key, **extra):
        now = int(time.time())
        claims = {"sub": f"user_{uuid7()}", "iss": "https://clerk.test", "iat": now, "exp": now + 60, **extra}
        return jwt.encode(claims, signer, algorithm="RS256", headers={"kid": "k"})

    async with session_scope() as db:
        email = f"{uuid7()}@x.test"
        invited = User(email=email, display_name="Invited")
        db.add(invited)
        await db.commit()
        # An unverified email must not take over the invited account.
        stranger = await auth.authenticate(db, dev_user=None, bearer=token(email=email), settings=config)
        assert stranger.user.id != invited.id
        owner = await auth.authenticate(
            db, dev_user=None, bearer=token(email=email, email_verified=True), settings=config
        )
        assert owner.user.id == invited.id and owner.expires_at
        for bad in (
            token(other),
            token(iss="https://evil.test"),
            token(exp=int(time.time()) - 60),
            token(azp="https://evil.test"),
            "garbage",
        ):
            with pytest.raises(AppError) as err:
                await auth.authenticate(db, dev_user=None, bearer=bad, settings=config)
            assert err.value.status == 401
        # The dev header is ignored once the bypass is off.
        with pytest.raises(AppError):
            await auth.authenticate(db, dev_user="alice@demo.local", bearer=None, settings=config)
        assert await db.scalar(select(User.external_auth_id).where(User.id == invited.id))
