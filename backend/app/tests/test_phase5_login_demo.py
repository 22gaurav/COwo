from app.api import demo as demo_api
from app.core.config import get_settings
from app.seeds import seed_demo_login
from app.seeds.seed_demo_login import LOGIN
from app.tests.helpers import until


async def test_the_login_demo_runs_from_drift_to_fix(users, ws):
    path = f"/admin{ws.path}/seed-login-demo"
    await users.bob.post(path, None, 403)
    demo = await users.alice.post(path)
    run = await until(users.sam, demo["run_id"], "awaiting_approval")
    assert run["current_driver_id"] == users.bob.id  # the backend teammate drives

    found = (await users.sam.get(f"{ws.path}/drift-alerts", params={"status": "open"}))["items"]
    by_type = {a["alert_type"]: a for a in found}
    assert set(by_type) == {"BREAKING_API_CHANGE", "SECURITY_INVARIANT_VIOLATION"}
    assert demo["frontend_branch_id"] in by_type["BREAKING_API_CHANGE"]["affected_branch_ids"]
    assert demo["security_branch_id"] in by_type["SECURITY_INVARIANT_VIOLATION"]["affected_branch_ids"]

    await users.priya.post(f"/runs/{run['id']}/steer", {"content": demo["fix"]}, 201)
    run = await until(users.sam, run["id"], "completed")
    assert (await users.sam.get(f"{ws.path}/drift-alerts", params={"status": "open"}))["items"] == []


async def test_loading_the_demo_again_starts_clean(users, ws):
    path = f"/admin{ws.path}/seed-login-demo"
    first = await users.alice.post(path, key="first-load")
    assert await users.alice.post(path, key="first-load") == first  # a double click loads it once
    await until(users.alice, first["run_id"], "awaiting_approval")
    second = await users.alice.post(path)
    await until(users.alice, second["run_id"], "awaiting_approval")
    branches = (await users.alice.get(f"{ws.path}/branches"))["items"]
    assert sorted(b["title"] for b in branches if b["status"] == "active" and not b["is_main"]) == [
        "Login API",
        "Login page",
        "Login security review",
    ]
    assert len((await users.alice.get(f"{ws.path}/drift-alerts", params={"status": "open"}))["items"]) == 2
    (contract,) = (await users.alice.get(f"{ws.path}/contracts", params={"contract_key": LOGIN}))["items"]
    assert contract["version"] == 1


async def test_outside_local_the_demo_needs_the_admin_secret(users, ws, monkeypatch):
    path = f"/admin{ws.path}/seed-login-demo"
    # Only the demo code sees production here: the test's sign-in works in local mode alone.
    deployed = get_settings().model_copy(update={"env": "production"})
    monkeypatch.setattr(demo_api, "get_settings", lambda: deployed)
    monkeypatch.setattr(seed_demo_login, "get_settings", lambda: deployed)
    await users.alice.post(path, None, 403)
    demo = await users.alice.post(path, headers={"X-Admin-Secret": "test-admin-secret"})
    branch = await users.alice.get(f"/branches/{demo['backend_branch_id']}")
    assert branch["owner_id"] == users.alice.id  # nobody else is spoken for
