"""Contracts, security rules, path ownership and the merge gate, through the public API."""

import asyncio
import uuid

import pytest

from app.services.llm_router import mock
from app.tests.conftest import Api
from app.tests.helpers import LOGIN, Socket, fork, say, scalar, sql, start, until, wait_until

LOGIN_KEY = "POST /api/v1/login"
NO_TOKENS = {
    "rule_key": "no_raw_token_in_json_body",
    "severity": "blocker",
    "statement": "Tokens never appear in a JSON body",
    "rule_spec": {"kind": "forbid_response_fields", "fields": ["token", "access_token", "jwt"]},
}
RENAMED = {**LOGIN, "response": {"profile": LOGIN["response"]["user"]}}
LEAKY = {**LOGIN, "response": {**LOGIN["response"], "access_token": "string"}}


def proposal(schema: dict | None = None, key: str = LOGIN_KEY, action: str = "define") -> dict:
    return {"contract_type": "api_route", "contract_key": key, "action": action, "schema_json": schema or {}}


async def put(api: Api, branch: dict, body: dict, expect: int = 200):
    return await api.call("PUT", f"/branches/{branch['id']}/contracts", expect, json=body)


async def alerts(api: Api, ws, **params) -> list[dict]:
    return (await api.get(f"{ws.path}/drift-alerts", params=params))["items"]


async def open_mr(api: Api, branch: dict, **body) -> dict:
    mr = await api.post(f"/branches/{branch['id']}/merge-requests", body, 201)

    async def done():
        now = await api.get(f"/merge-requests/{mr['id']}")
        return now if now["status"] != "analyzing" else None

    return await wait_until(done)


async def approve(api: Api, mr: dict, expect: int = 200, **body):
    return await api.post(f"/merge-requests/{mr['id']}/approve", body, expect)


@pytest.fixture
async def login(users, ws):
    """main has the login contract. Frontend reads `user` from it, backend and security have branches too."""
    await users.alice.post(f"{ws.path}/contracts", {**proposal(LOGIN), "owner_domain": "backend"}, 201)
    ws.front = await fork(users.alice, ws, "Login page")
    ws.back = await fork(users.bob, ws, "Login API")
    ws.sec = await fork(users.priya, ws, "Login review")
    await put(
        users.alice, ws.front, proposal({"response": {"user": LOGIN["response"]["user"]}}, action="use")
    )
    return ws


async def test_a_renamed_field_is_flagged_to_frontend_at_once(users, login, server):
    async with Socket(server, login, users.alice) as alice:
        await put(users.bob, login.back, proposal(RENAMED))
        event = await alice.wait_for("drift_alert_created")
    assert login.front["id"] in event["affected_branch_ids"]
    (alert,) = await alerts(users.alice, login, status="open")
    assert (alert["alert_type"], alert["severity"]) == ("BREAKING_API_CHANGE", "blocker")
    assert login.front["id"] in alert["affected_branch_ids"]
    assert "user" in alert["message"] and "profile" in alert["message"]
    assert alert["source_domain"] == "backend"
    assert [a["id"] for a in await alerts(users.alice, login, branch_id=login.front["id"])] == [alert["id"]]

    # Checking again does not repeat the alert, and going back to the old shape resolves it.
    await put(users.bob, login.back, proposal(RENAMED))
    assert len(await alerts(users.alice, login)) == 1
    await put(users.bob, login.back, proposal(LOGIN))
    assert await alerts(users.alice, login, status="open") == []


async def test_a_leaked_token_blocks_the_merge_until_an_admin_overrides_it(users, login):
    await users.priya.post(f"{login.path}/security-invariants", NO_TOKENS, 201)
    await say(users.bob, login.back["id"], "Return the token")
    await put(users.bob, login.back, proposal(LEAKY))
    mr = await open_mr(users.bob, login.back)
    assert mr["status"] == "blocked_by_drift"
    assert (await approve(users.alice, mr, 409))["error"]["code"] == "BLOCKED_BY_DRIFT"

    (alert,) = await alerts(users.alice, login, status="open", severity="blocker")
    assert alert["alert_type"] == "SECURITY_INVARIANT_VIOLATION"
    assert alert["invariant_rule_key"] == "no_raw_token_in_json_body"
    assert login.sec["id"] in alert["affected_branch_ids"]

    path = f"/drift-alerts/{alert['id']}"
    assert (await users.bob.post(f"{path}/resolve", None, 409))["error"]["code"] == "STILL_PRESENT"
    for body in ({}, {"reason": ""}, {"reason": "   "}):
        await users.alice.post(f"{path}/override", body, 422)
    await users.bob.post(f"{path}/override", {"reason": "please"}, 403)
    # Priya is on the security team, but only an editor: not enough for a blocking security rule.
    await users.priya.post(f"{path}/override", {"reason": "please"}, 403)
    done = await users.alice.post(f"{path}/override", {"reason": "Internal client only"})
    assert (done["status"], done["override_reason"]) == ("overridden", "Internal client only")
    logged = await scalar(
        "SELECT payload->>'override_reason' FROM audit_events WHERE action = 'drift_alert.overridden' "
        "AND target_id = :id",
        id=uuid.UUID(alert["id"]),
    )
    assert logged == "Internal client only"

    assert (await users.bob.get(f"/merge-requests/{mr['id']}"))["status"] == "ready"
    assert (await approve(users.alice, mr))["status"] == "merged"
    (contract,) = (await users.bob.get(f"{login.path}/contracts"))["items"]
    assert contract["version"] == 2 and "access_token" in contract["schema_json"]["response"]


async def test_fixing_the_cause_unblocks_the_merge(users, login):
    await users.priya.post(f"{login.path}/security-invariants", NO_TOKENS, 201)
    await say(users.bob, login.back["id"], "Return the token")
    await put(users.bob, login.back, proposal(LEAKY))
    mr = await open_mr(users.bob, login.back)
    await put(users.bob, login.back, proposal({**LOGIN, "status_codes": [200, 401]}))
    mr = await users.bob.get(f"/merge-requests/{mr['id']}")
    assert mr["status"] == "ready"
    # The reviewer saw other contract changes than the branch now has, so they must look again.
    assert (await approve(users.alice, mr, 409))["error"]["code"] == "STALE_CONTRACTS"
    await users.bob.post(f"/merge-requests/{mr['id']}/recheck")

    async def ready():
        return (await users.bob.get(f"/merge-requests/{mr['id']}"))["status"] == "ready"

    await wait_until(ready)
    await approve(users.alice, mr)


async def test_an_override_covers_only_that_change(users, login):
    await put(users.bob, login.back, proposal(RENAMED))
    (alert,) = await alerts(users.alice, login, status="open")
    # A contract break is not a security rule: the security team may accept it.
    await users.priya.post(f"/drift-alerts/{alert['id']}/override", {"reason": "Agreed"})
    await put(users.bob, login.back, proposal({**LOGIN, "response": {}}))
    (new,) = await alerts(users.alice, login, status="open")
    assert new["id"] != alert["id"]


async def test_merge_updates_the_ledger_and_revert_restores_it(users, login, server):
    await say(users.bob, login.back["id"], "Rename user")
    await put(users.bob, login.back, proposal(RENAMED))
    await put(users.bob, login.back, proposal({"response": {"ok": "boolean"}}, "POST /api/v1/logout"))
    await users.bob.call(
        "PUT", f"/branches/{login.back['id']}/artifacts", json={"file_path": "api/login.py", "content": "x"}
    )
    (alert,) = await alerts(users.alice, login, status="open")
    await users.alice.post(f"/drift-alerts/{alert['id']}/override", {"reason": "Frontend agreed"})
    mr = await open_mr(users.bob, login.back)
    assert {c["contract_key"]: c["action"] for c in mr["proposed_contract_changes"]} == {
        LOGIN_KEY: "change",
        "POST /api/v1/logout": "add",
    }
    async with Socket(server, login, users.sam) as sam:
        await approve(users.alice, mr)
        assert LOGIN_KEY in (await sam.wait_for("contract_updated"))["contract_keys"]
        assert (await sam.wait_for("main_updated"))["version"] == 2

    active = {c["contract_key"]: c for c in (await users.bob.get(f"{login.path}/contracts"))["items"]}
    assert active[LOGIN_KEY]["version"] == 2 and "profile" in active[LOGIN_KEY]["schema_json"]["response"]
    assert active[LOGIN_KEY]["owner_domain"] == "backend"
    head = (await users.bob.get(f"/branches/{login.main}/messages"))["items"][-1]
    assert head["role"] == "squash_commit"
    assert LOGIN_KEY in head["content"] and "profile" in head["content"]
    (file,) = (await users.sam.get(f"/branches/{login.main}/artifacts"))["items"]
    assert (file["file_path"], file["is_merged"]) == ("api/login.py", True)
    # Frontend still reads `user`: its own branch is now the one with a problem.
    (alert,) = await alerts(users.alice, login, status="open")
    assert alert["source_branch_id"] == login.front["id"]

    # The missed merge reaches the stale branch with its contract diff.
    synced = await users.alice.post(f"/branches/{login.front['id']}/rebase")
    assert "profile" in str(synced) or "profile" in str(
        await users.alice.get(f"/branches/{login.front['id']}/messages")
    )

    await users.alice.post(f"/merge-requests/{mr['id']}/revert")
    active = {c["contract_key"]: c for c in (await users.bob.get(f"{login.path}/contracts"))["items"]}
    assert list(active) == [LOGIN_KEY]
    assert active[LOGIN_KEY]["version"] == 1 and "user" in active[LOGIN_KEY]["schema_json"]["response"]
    assert await alerts(users.alice, login, status="open") == []
    assert (await users.sam.get(f"/branches/{login.main}/artifacts"))["items"] == []


async def test_revert_leaves_later_contract_changes_alone(users, login):
    await say(users.bob, login.back["id"], "Add a code")
    await put(users.bob, login.back, proposal({**LOGIN, "status_codes": [200]}))
    mr = await open_mr(users.bob, login.back)
    await approve(users.alice, mr)
    newest = {**LOGIN, "status_codes": [200, 429]}
    await users.alice.post(f"{login.path}/contracts", proposal(newest), 201)
    await users.alice.post(f"/merge-requests/{mr['id']}/revert")
    (contract,) = (await users.bob.get(f"{login.path}/contracts"))["items"]
    assert (contract["version"], contract["schema_json"]["status_codes"]) == (3, [200, 429])


async def test_contracts_agreed_in_chat_are_extracted_and_checked(users, login):
    await users.priya.post(f"{login.path}/security-invariants", NO_TOKENS, 201)
    await say(users.bob, login.back["id"], "Contract (POST /api/v1/refresh): token:string")
    mr = await open_mr(users.bob, login.back)
    assert mr["status"] == "blocked_by_drift"
    assert [c["contract_key"] for c in mr["squash_summary"]["contracts"]] == ["POST /api/v1/refresh"]
    # Withdrawing the proposal is a fix too.
    params = {"contract_type": "api_route", "contract_key": "POST /api/v1/refresh"}
    assert await users.bob.delete(f"/branches/{login.back['id']}/contracts", params=params) == []
    assert (await users.bob.get(f"/merge-requests/{mr['id']}"))["status"] == "ready"


async def test_a_cherry_pick_takes_only_its_own_contracts(users, login):
    await say(users.bob, login.back["id"], "Contract (GET /api/v1/one): ok:boolean")
    await say(users.bob, login.back["id"], "Contract (GET /api/v1/two): ok:boolean")
    history = (await users.bob.get(f"/branches/{login.back['id']}/messages"))["items"]
    pick = next(m["id"] for m in history if "one" in m["content"] and m["role"] == "user")
    mr = await open_mr(users.bob, login.back, mode="cherry_pick", selected_msg_ids=[pick])
    await approve(users.alice, mr)
    keys = {c["contract_key"] for c in (await users.bob.get(f"{login.path}/contracts"))["items"]}
    assert keys == {LOGIN_KEY, "GET /api/v1/one"}


async def test_path_ownership_guard(users, ws):
    await fork(users.alice, ws, "Pages", owned_paths=["frontend/**"])
    back = await fork(users.bob, ws, "API", owned_paths=["backend/**"])
    path = f"/branches/{back['id']}/artifacts"
    write = {"file_path": "frontend/login.tsx", "content": "export {}"}
    assert (await users.bob.call("PUT", path, 409, json=write))["error"]["code"] == "PATH_OWNERSHIP_OVERLAP"
    await users.bob.call("PUT", path, 409, json=write)
    (alert,) = await alerts(users.alice, ws, status="open")
    assert (alert["alert_type"], alert["severity"]) == ("PATH_OWNERSHIP_OVERLAP", "blocker")
    assert (await users.bob.get(path))["items"] == []

    await users.bob.call("PUT", path, json={"file_path": "backend/login.py", "content": "pass"})
    await users.bob.call("PUT", path, 422, json={"file_path": "../etc/passwd", "content": "x"})
    await users.sam.call("PUT", path, 403, json=write)
    await users.alice.call("PUT", f"/branches/{ws.main}/artifacts", 409, json=write)

    await users.alice.patch(ws.path, {"enforce_path_ownership": False})
    await users.bob.call("PUT", path, json=write)
    assert [f["file_path"] for f in (await users.bob.get(path))["items"]] == [
        "backend/login.py",
        "frontend/login.tsx",
    ]


async def test_a_team_folder_is_guarded_before_anyone_claims_it(users, ws):
    back = await fork(users.bob, ws, "API")  # a backend branch without owned paths
    path = f"/branches/{back['id']}/artifacts"
    write = {"file_path": "frontend/login.tsx", "content": "x"}
    assert (await users.bob.call("PUT", path, 409, json=write))["error"]["code"] == "PATH_OWNERSHIP_OVERLAP"
    await users.bob.call("PUT", path, json={"file_path": "docs/login.md", "content": "x"})


async def test_branches_of_one_team_share_its_files(users, ws):
    await fork(users.bob, ws, "API", domain_role="backend", owned_paths=["backend/**"])
    second = await fork(users.bob, ws, "Profile API", domain_role="backend")
    path = f"/branches/{second['id']}/artifacts"
    await users.bob.call("PUT", path, json={"file_path": "backend/profile.py", "content": "pass"})
    pages = await fork(users.alice, ws, "Pages", domain_role="frontend")
    write = {"file_path": "backend/profile.py", "content": "x"}
    await users.alice.call("PUT", f"/branches/{pages['id']}/artifacts", 409, json=write)


async def test_overriding_a_path_alert_lets_that_file_through(users, ws):
    await fork(users.alice, ws, "Pages", owned_paths=["frontend/**"])
    back = await fork(users.bob, ws, "API", owned_paths=["backend/**"])
    path, write = f"/branches/{back['id']}/artifacts", {"file_path": "frontend/a.tsx", "content": "1"}
    refused = await users.bob.call("PUT", path, 409, json=write)
    alert_id = refused["error"]["details"]["alert_id"]
    await users.alice.post(f"/drift-alerts/{alert_id}/override", {"reason": "One shared file"})
    await users.bob.call("PUT", path, json=write)
    await users.bob.call("PUT", path, 409, json={**write, "file_path": "frontend/b.tsx"})


async def test_who_may_change_the_ledger(users, ws):
    route = f"{ws.path}/contracts"
    await users.sam.post(route, proposal(LOGIN), 403)
    await users.bob.post(route, proposal(LOGIN), 201)  # new: any editor
    await users.bob.post(route, proposal(RENAMED), 403)  # changing it: owner or admin
    await users.alice.post(route, proposal(RENAMED), 201)
    history = (await users.sam.get(route, params={"status": "superseded"}))["items"]
    assert [c["version"] for c in history] == [1]

    rules = f"{ws.path}/security-invariants"
    await users.bob.post(rules, NO_TOKENS, 403)
    await users.priya.post(rules, NO_TOKENS, 201)
    await users.priya.post(rules, {**NO_TOKENS, "status": "disabled"}, 403)
    await users.alice.post(rules, {**NO_TOKENS, "rule_spec": {"kind": "run_code", "code": "1"}}, 422)
    refused = await users.alice.post(route, proposal(LEAKY), 409)
    assert refused["error"]["code"] == "SECURITY_INVARIANT_VIOLATION"
    await users.alice.post(rules, {**NO_TOKENS, "status": "disabled"}, 201)
    await users.alice.post(route, proposal(LEAKY), 201)


async def test_a_new_rule_checks_open_branches_at_once(users, login):
    await put(users.bob, login.back, proposal({"response": {"jwt": "string"}}, "POST /api/v1/sso"))
    assert await alerts(users.alice, login) == []
    await users.alice.post(f"{login.path}/security-invariants", NO_TOKENS, 201)
    (alert,) = await alerts(users.alice, login, status="open")
    assert alert["source_branch_id"] == login.back["id"]


async def test_private_drift_stays_private(users, login, server):
    hidden = await fork(users.bob, login, "Secret plan", visibility="private")
    quiet = await fork(users.alice, login, "Quiet", visibility="private")
    await put(users.alice, quiet, proposal({"response": {"user": {"type": "object"}}}, action="use"))
    async with Socket(server, login, users.priya) as priya, Socket(server, login, users.bob) as bob:
        await put(users.bob, hidden, proposal(RENAMED))
        await bob.wait_for("drift_alert_created")
        await asyncio.sleep(0.1)
        assert [e for e in priya.events if e["type"].startswith("drift")] == []
    assert await alerts(users.priya, login) == [] and len(await alerts(users.bob, login)) == 1
    alert_id = (await alerts(users.bob, login))[0]["id"]
    await users.alice.post(f"/drift-alerts/{alert_id}/override", {"reason": "x"}, 403)
    await users.alice.get(f"{login.path}/drift-alerts", 403, params={"branch_id": hidden["id"]})
    # A team branch that affects someone's private branch does not name that branch to others.
    async with Socket(server, login, users.priya) as priya:
        await put(users.bob, login.back, proposal(RENAMED))
        event = await priya.wait_for("drift_alert_created")
    assert quiet["id"] not in event["affected_branch_ids"]
    (seen,) = await alerts(users.priya, login)
    assert quiet["id"] not in seen["affected_branch_ids"]
    mine = next(a for a in await alerts(users.alice, login) if a["source_branch_id"] == login.back["id"])
    assert quiet["id"] in mine["affected_branch_ids"]


async def test_alert_and_contract_lists_use_cursors(users, ws):
    for i in range(5):
        await users.alice.post(f"{ws.path}/contracts", proposal(LOGIN, f"GET /api/v1/r{i}"), 201)
    seen, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = await users.sam.get(f"{ws.path}/contracts", params=params)
        seen += [c["contract_key"] for c in page["items"]]
        if not (cursor := page["next_cursor"]):
            break
    assert seen == [f"GET /api/v1/r{i}" for i in (4, 3, 2, 1, 0)]


async def test_an_agent_that_breaks_a_contract_is_caught_before_merge(users, login):
    run = await start(users.bob, login.back, f'rename "user" to "profile" in {LOGIN_KEY}')
    run = await until(users.bob, run["id"], "awaiting_approval")
    mr = await open_mr(users.bob, login.back)
    assert mr["status"] == "blocked_by_drift"
    assert (await approve(users.alice, mr, 409))["error"]["code"] == "BLOCKED_BY_DRIFT"


# --- integrations --------------------------------------------------------------------------------


async def test_mcp_context_and_check_without_a_model(users, login, monkeypatch):
    path = f"{login.path}/integration-token"
    context, check = "/integrations/mcp/context", "/integrations/mcp/check-contract"
    assert (await users.alice.get(path))["enabled"] is False
    await users.alice.get(context, 401)  # off by default, and a signed-in user is not enough
    await users.bob.post(path, None, 403)
    token = (await users.alice.post(path))["token"]
    assert token not in str(await sql("SELECT * FROM workspaces WHERE id = :id", id=uuid.UUID(login.id)))
    await users.alice.post(f"{login.path}/security-invariants", NO_TOKENS, 201)

    async def no_model(*_, **__):
        raise AssertionError("a model was called")

    monkeypatch.setattr(mock.MockLLMProvider, "stream", no_model)
    bearer = {"Authorization": f"Bearer {token}"}
    bundle = await users.sam.get(context, headers=bearer)
    assert [c["contract_key"] for c in bundle["contracts"]] == [LOGIN_KEY]
    assert [r["rule_key"] for r in bundle["security_invariants"]] == [NO_TOKENS["rule_key"]]

    async def ask(schema):
        return await users.sam.post(check, {"contracts": [proposal(schema)]}, headers=bearer)

    renamed = await ask(RENAMED)
    assert renamed["ok"] is False and renamed["findings"][0]["alert_type"] == "BREAKING_API_CHANGE"
    leaky = await ask(LEAKY)
    assert [f["invariant_rule_key"] for f in leaky["findings"]] == [NO_TOKENS["rule_key"]]
    assert (await ask(LOGIN)) == {"ok": True, "findings": []}
    assert (
        await scalar("SELECT count(*) FROM drift_alerts WHERE workspace_id = :id", id=uuid.UUID(login.id))
        == 0
    )  # asking stores nothing

    hook = await users.sam.post(
        "/integrations/github/webhook",
        {"action": "opened", "pull_request": {"number": 1}, "contracts": [proposal(RENAMED)]},
        202,
        headers={**bearer, "X-GitHub-Event": "pull_request"},
    )
    assert hook["posted"] is False and "profile" in hook["comment_preview"]

    await users.alice.delete(path)
    await users.sam.get(context, 401, headers=bearer)
