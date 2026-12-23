"""Phase 2: live agent runs. Watch, pause, steer, hand off, and survive a restart."""

import asyncio
import json
import uuid

import pytest

from app.db.session import session_scope
from app.models import Branch
from app.services.agent_runner.machine import Next, Situation, next_step
from app.services.agent_runner.runner import recover_interrupted_runs, runs
from app.services.agent_runner.work import parse_work
from app.services.contracts.ledger import prompt_context
from app.services.dag.ancestry import context_ancestry
from app.services.llm_router.prompt import build_plan
from app.tests.helpers import Socket, fork, scalar, send_raw, sql, wait_until

LOGIN = {
    "request": {"email": "string", "password": "string"},
    "response": {"user": {"type": "object", "fields": {"id": "string"}}},
    "auth": "none",
}


async def start(
    api, branch: dict, goal: str = "Build POST /api/v1/logout", expect: int = 201, **body
) -> dict:
    return await api.post(f"/branches/{branch['id']}/runs", {"goal": goal, **body}, expect)


async def until(api, run_id: str, *statuses: str) -> dict:
    async def reached():
        run = await api.get(f"/runs/{run_id}")
        return run if run["status"] in statuses else None

    return await wait_until(reached, timeout=10)


async def in_step(api, run_id: str, kind: str) -> dict:
    async def reached():
        run = await api.get(f"/runs/{run_id}")
        return run if any(s["step_type"] == kind and s["status"] == "running" for s in run["steps"]) else None

    return await wait_until(reached)


async def add_contract(
    ws, key: str = "POST /api/v1/login", schema: dict = LOGIN, domain: str = "backend"
) -> None:
    from app.services.contracts.ledger import write_contract
    from app.services.contracts.schemas import Proposal

    proposal = Proposal(contract_type="api_route", contract_key=key, schema_json=schema)
    async with session_scope() as db:
        await write_contract(
            db,
            uuid.UUID(ws.id),
            contract_type="api_route",
            contract_key=proposal.contract_key,
            schema=proposal.schema_json,
            current=None,
            owner_domain=domain,
        )
        await db.commit()


def kinds(run: dict) -> list[str]:
    return [s["step_type"] for s in run["steps"]]


async def test_a_run_goes_through_every_step_and_the_team_watches(users, ws, server):
    branch = await fork(users.bob, ws, "logout")
    async with Socket(server, ws, users.sam) as sam:  # a viewer can watch
        run = await start(users.bob, branch, "Build POST /api/v1/logout and write backend/logout.py")
        run = await until(users.sam, run["id"], "completed")
        await sam.wait_for("run_step_completed")
        await wait_until(lambda: _ended(sam))
    assert kinds(run) == ["plan", "execute", "artifact_write", "contract_check", "summary"]
    assert [s["status"] for s in run["steps"]] == ["completed"] * 5
    assert [s["step_index"] for s in run["steps"]] == [0, 1, 2, 3, 4]
    assert run["steps"][1]["proposed_contracts"][0]["contract_key"] == "POST /api/v1/logout"

    mine = [e for e in sam.events if e["data"].get("run_id") == run["id"]]
    names = [e["type"] for e in mine]
    assert names[0] == "run_status_changed" and names[1] == "run_step_started"
    assert names.count("run_step_started") == names.count("run_step_completed") == 5
    # The live text adds up to exactly what was stored.
    for step in run["steps"][:2]:
        deltas = [
            e["data"] for e in mine if e["type"] == "run_step_delta" and e["data"]["step_id"] == step["id"]
        ]
        assert "".join(d["text"] for d in deltas) == step["output_content"]
        assert [d["offset"] for d in deltas] == sorted(d["offset"] for d in deltas)

    # The goal and each model step are ordinary messages, so the thread and the merge check see them.
    messages = (await users.sam.get(f"/branches/{branch['id']}/messages"))["items"]
    assert [m["role"] for m in messages] == ["user", "assistant", "assistant", "assistant"]
    assert {m["metadata"]["run_id"] for m in messages} == {run["id"]}


async def _ended(socket: Socket) -> bool:
    return any(
        e["type"] == "run_status_changed" and e["data"]["status"] == "completed" for e in socket.events
    )


async def test_viewers_cannot_touch_a_run(users, ws):
    branch = await fork(users.bob, ws, "b")
    await start(users.sam, branch, expect=403)
    run = await until(users.bob, (await start(users.bob, branch))["id"], "completed")
    for action, body in (
        ("pause", None),
        ("resume", None),
        ("cancel", None),
        ("steer", {"content": "x"}),
        ("claim", {"expected_state_version": 1}),
        ("handoff", {"expected_state_version": 1, "target_domain": "security"}),
        ("approve-step", {"expected_state_version": 1}),
    ):
        await users.sam.post(f"/runs/{run['id']}/{action}", body, 403)
        await users.bob.post(f"/runs/{run['id']}/{action}", body, 409)  # it is over
    await users.bob.post(f"/branches/{ws.main}/runs", {"goal": "x"}, 409)


async def test_pause_keeps_partial_output_and_resume_continues(users, ws, settings):
    settings(mock_token_delay_ms=20)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)

    async def talking():
        return (await users.bob.get(f"/runs/{run['id']}"))["steps"][-1]["output_content"]

    await wait_until(talking)
    paused = await users.priya.post(f"/runs/{run['id']}/pause")  # any editor can
    assert paused["status"] == "paused" and paused["error_reason"] == "PAUSED_BY_TEAMMATE"
    (step,) = paused["steps"]
    assert step["status"] == "canceled" and step["token_usage"]["aborted"] is True
    assert 0 < len(step["output_content"]) < 200 and uuid.UUID(run["id"]) not in runs.drives
    last = (await users.bob.get(f"/branches/{branch['id']}/messages"))["items"][-1]
    assert last["content"] == step["output_content"] and last["metadata"]["aborted"] is True

    # While it is paused, the thread is free for ordinary chat.
    assert (await send_raw(users.bob, branch["id"], "a quick question")).status_code == 200
    settings(mock_token_delay_ms=0)
    await users.bob.post(f"/runs/{run['id']}/resume")
    done = await until(users.bob, run["id"], "completed")
    assert kinds(done) == ["plan", "plan", "execute", "contract_check", "summary"]
    await users.bob.post(f"/runs/{run['id']}/resume", None, 409)


async def test_chat_waits_for_a_running_agent(users, ws, settings):
    settings(mock_step_delay_ms=300)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    refused = await send_raw(users.priya, branch["id"], "hi")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "BRANCH_BUSY"
    await users.priya.post(f"/branches/{branch['id']}/runs", {"goal": "another"}, 409)
    await users.bob.post(f"/runs/{run['id']}/cancel")
    canceled = await users.bob.get(f"/runs/{run['id']}")
    assert canceled["status"] == "canceled" and canceled["steps"][0]["status"] == "canceled"
    await start(users.priya, branch, "a new one")


async def test_concurrent_steering_is_numbered_and_followed_in_order(users, ws, settings, server):
    settings(mock_step_delay_ms=250)
    branch = await fork(users.bob, ws, "b")
    async with Socket(server, ws, users.sam) as sam:
        run = await start(users.bob, branch)
        people = [users.alice, users.bob, users.priya]
        sent = await asyncio.gather(
            *(
                people[i % 3].post(f"/runs/{run['id']}/steer", {"content": f"instruction {i}"}, 201)
                for i in range(12)
            )
        )
        await sam.wait_for("steer_queued")
        assert "instruction" not in json.dumps([e for e in sam.events if e["type"] == "steer_queued"])
    assert sorted(s["seq"] for s in sent) == list(range(1, 13))
    settings(mock_step_delay_ms=0)
    done = await until(users.bob, run["id"], "completed")
    by_seq = {s["seq"]: s["content"] for s in sent}
    heard = [s for step in done["steps"] for s in step["input_summary"].get("steers", [])]
    assert [(s["seq"], s["content"]) for s in heard] == sorted(by_seq.items())  # all, once, in order
    assert all(s["consumed_at_step_index"] is not None for s in done["steers"])
    assert {s["author"] for s in heard} == {"Alice", "Bob", "Priya"}
    # Each one is also a message at the tail of the branch, and none changed an existing message.
    stored = [
        m
        for m in (await users.bob.get(f"/branches/{branch['id']}/messages"))["items"]
        if m["role"] == "steer"
    ]
    assert [m["metadata"]["steer_seq"] for m in stored] == list(range(1, 13))


async def test_steering_an_interrupted_step_is_not_lost(users, ws, settings):
    settings(mock_step_delay_ms=300)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    await users.alice.post(f"/runs/{run['id']}/steer", {"content": "use snake_case"}, 201)
    await in_step(users.bob, run["id"], "execute")  # it has read the instruction
    await users.bob.post(f"/runs/{run['id']}/pause")
    assert (await users.bob.get(f"/runs/{run['id']}"))["steers"][0]["consumed_at_step_index"] is None
    settings(mock_step_delay_ms=0)
    await users.bob.post(f"/runs/{run['id']}/resume")
    done = await until(users.bob, run["id"], "completed")
    retry = next(s for s in done["steps"] if s["step_type"] == "execute" and s["status"] == "completed")
    assert retry["input_summary"]["steers"][0]["content"] == "use snake_case"


async def test_steering_after_the_work_starts_another_round(users, ws, settings):
    settings(mock_step_delay_ms=200)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    await in_step(users.bob, run["id"], "summary")
    await users.priya.post(
        f"/runs/{run['id']}/steer", {"content": 'add "reason" to POST /api/v1/logout'}, 201
    )
    settings(mock_step_delay_ms=0)
    done = await until(users.bob, run["id"], "completed")
    assert kinds(done) == [
        "plan",
        "execute",
        "contract_check",
        "summary",
        "execute",
        "contract_check",
        "summary",
    ]
    assert "reason" in done["steps"][4]["proposed_contracts"][0]["schema_json"]["response"]


async def test_handoff_and_claim(users, ws, settings, server):
    settings(mock_step_delay_ms=300)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    before = await scalar("SELECT count(*) FROM messages WHERE branch_id = :b", b=branch["id"])
    url = f"/runs/{run['id']}"
    offer = {
        "expected_state_version": run["state_version"],
        "target_domain": "security",
        "note": "check cookies",
    }
    await users.priya.post(f"{url}/handoff", offer, 403)  # not hers to give away
    async with Socket(server, ws, users.sam) as sam:
        offered = await users.bob.post(f"{url}/handoff", offer)
        assert offered["status"] == "awaiting_handoff" and offered["handoff_target_domain"] == "security"
        assert offered["steps"][0]["status"] == "canceled"
        assert (await sam.wait_for("handoff_requested"))["target_domain"] == "security"
        version = offered["state_version"]
        stale = await users.priya.post(f"{url}/claim", {"expected_state_version": version - 1}, 409)
        assert stale["error"]["code"] == "STALE_RUN_STATE"
        settings(mock_step_delay_ms=0)
        claimed = await users.priya.post(f"{url}/claim", {"expected_state_version": version})
        assert claimed["current_driver_id"] == users.priya.id and claimed["handoff_note"] is None
        assert (await sam.wait_for("driver_changed"))["driver_id"] == users.priya.id
    done = await until(users.bob, run["id"], "completed")
    assert {s["actor_driver_id"] for s in done["steps"][1:]} == {users.priya.id}

    rows = (await users.bob.get(f"/branches/{branch['id']}/messages"))["items"]
    notes = [m["content"] for m in rows if m["role"] == "handoff"]
    assert notes == [
        "Bob handed the run to the security team.\n\nNote: check cookies",
        "Priya took the wheel from Bob.",
    ]
    # Nothing was copied: two notes and the new steps are all that was added.
    assert len(rows) == before + 2 + 3
    actions = [e["action"] for e in (await users.alice.get(f"{ws.path}/audit"))["items"]]
    assert {"run.handed_off", "run.claimed"} <= set(actions)


async def test_an_offer_to_one_person_is_theirs(users, ws, settings):
    settings(mock_step_delay_ms=300)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    url = f"/runs/{run['id']}"
    for bad in (
        {"target_user_id": users.sam.id},  # a viewer cannot drive
        {"target_user_id": users.bob.id},
        {"target_user_id": users.alice.id, "target_domain": "infra"},
        {},
    ):
        await users.bob.post(f"{url}/handoff", {"expected_state_version": run["state_version"], **bad}, 422)
    offered = await users.bob.post(
        f"{url}/handoff", {"expected_state_version": run["state_version"], "target_user_id": users.alice.id}
    )
    await users.priya.post(f"{url}/claim", {"expected_state_version": offered["state_version"]}, 403)
    taken_back = await users.bob.post(f"{url}/claim", {"expected_state_version": offered["state_version"]})
    assert taken_back["current_driver_id"] == users.bob.id


@pytest.mark.parametrize("second", ["claim", "handoff"])
async def test_simultaneous_claims_have_one_winner(users, ws, settings, second):
    branch = await fork(users.bob, ws, "b")
    settings(mock_step_delay_ms=300)
    run = await start(users.bob, branch)
    paused = await users.bob.post(f"/runs/{run['id']}/pause")
    settings(mock_step_delay_ms=0)
    body = {"expected_state_version": paused["state_version"]}

    async def attempt(api, action):
        extra = {"target_domain": "infra"} if action == "handoff" else {}
        return await api.http.post(
            f"/runs/{run['id']}/{action}",
            json={**body, **extra},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )

    first, other = await asyncio.gather(attempt(users.priya, "claim"), attempt(users.alice, second))
    assert sorted([first.status_code, other.status_code]) == [200, 409]
    driver = (await users.bob.get(f"/runs/{run['id']}"))["current_driver_id"]
    if first.status_code == 200:
        assert driver == users.priya.id
    else:
        assert driver == (users.alice.id if second == "claim" else users.bob.id)


async def test_departing_driver_leaves_the_run_waiting(users, ws, settings, server):
    settings(mock_step_delay_ms=300)
    branch = await fork(users.alice, ws, "b")
    run = await start(users.bob, branch)
    async with Socket(server, ws, users.alice) as alice, Socket(server, ws, users.sam) as sam:
        await users.alice.delete(f"{ws.path}/members/{users.bob.id}")
        assert (await alice.wait_for("run_needs_driver"))["run_id"] == run["id"]
        assert not [e for e in sam.events if e["type"] == "run_needs_driver"]
    waiting = await users.alice.get(f"/runs/{run['id']}")
    assert waiting["status"] == "awaiting_handoff" and waiting["error_reason"] == "DRIVER_LEFT"
    assert waiting["steps"][0]["status"] == "canceled"
    await users.bob.get(f"/runs/{run['id']}", 403)
    settings(mock_step_delay_ms=0)
    await users.priya.post(f"/runs/{run['id']}/claim", {"expected_state_version": waiting["state_version"]})
    assert (await until(users.alice, run["id"], "completed"))["current_driver_id"] == users.priya.id


async def test_private_runs_leak_nothing(users, ws, settings, server):
    settings(mock_step_delay_ms=50)
    branch = await fork(users.bob, ws, "SECRET-TITLE", visibility="private")
    async with Socket(server, ws, users.alice) as alice, Socket(server, ws, users.bob) as bob:
        run = await start(users.bob, branch, "SECRET goal: build POST /api/v1/secret")
        await users.bob.post(f"/runs/{run['id']}/steer", {"content": "SECRET steer"}, 201)
        await until(users.bob, run["id"], "completed")
        await bob.wait_for("run_step_completed")
        assert not [e for e in alice.events if e["type"] not in ("ready", "presence")]
        for path in (f"/runs/{run['id']}", f"/branches/{branch['id']}/messages"):
            await users.alice.get(path, 403)
        await users.alice.post(f"/runs/{run['id']}/steer", {"content": "x"}, 403)
        assert (await users.alice.get(f"{ws.path}/runs", params={"status": "all"}))["items"] == []
        audit = json.dumps(await users.alice.get(f"{ws.path}/audit"))
        assert "SECRET" not in audit

        # Making a branch private in the middle of a run cuts the live text off for everyone else.
        shared = await fork(users.bob, ws, "shared")
        settings(mock_token_delay_ms=20)
        run = await start(users.bob, shared)
        await alice.wait_for("run_step_delta")
        await users.bob.patch(f"/branches/{shared['id']}", {"visibility": "private"})
        await asyncio.sleep(0.1)
        seen = len(alice.events)
        await asyncio.sleep(0.4)
        assert len(alice.events) == seen
        await users.bob.post(f"/runs/{run['id']}/cancel")


async def test_restart_keeps_completed_steps(users, ws, settings):
    settings(mock_step_delay_ms=200)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)
    before = await in_step(users.bob, run["id"], "execute")
    # Freeze the process's view, then do what a fresh process does at startup.
    drive = runs.drives[uuid.UUID(run["id"])]
    drive.task.cancel()
    await asyncio.wait({drive.task})
    await recover_interrupted_runs()
    after = await users.bob.get(f"/runs/{run['id']}")
    assert after["status"] == "paused" and after["error_reason"] == "SERVER_RESTARTED"
    assert after["steps"][0] == before["steps"][0]
    assert after["steps"][1]["status"] == "canceled"
    assert (
        await scalar(
            "SELECT reserved_micro_usd FROM workspace_subscriptions WHERE workspace_id = :w", w=ws.id
        )
        == 0
    )
    settings(mock_step_delay_ms=0)
    await users.bob.post(f"/runs/{run['id']}/resume")
    done = await until(users.bob, run["id"], "completed")
    assert kinds(done) == ["plan", "execute", "execute", "contract_check", "summary"]


async def test_start_and_steer_are_idempotent(users, ws):
    branch = await fork(users.bob, ws, "b")
    key, url = str(uuid.uuid4()), f"/branches/{branch['id']}/runs"
    first = await users.bob.post(url, {"goal": "g"}, 201, key=key)
    again = await users.bob.post(url, {"goal": "g"}, 201, key=key)
    assert first["id"] == again["id"]
    await users.bob.post(url, {"goal": "other"}, 422, key=key)
    assert await scalar("SELECT count(*) FROM agent_runs WHERE branch_id = :b", b=branch["id"]) == 1
    await until(users.bob, first["id"], "completed")

    run = await start(users.bob, await fork(users.bob, ws, "c"), max_steps=3)
    run = await until(users.bob, run["id"], "paused", "completed")
    assert run["error_reason"] == "MAX_STEPS_REACHED"
    key = str(uuid.uuid4())
    notes = [
        await users.alice.post(f"/runs/{run['id']}/steer", {"content": "x"}, 201, key=key) for _ in range(2)
    ]
    assert notes[0] == notes[1]
    assert len((await users.bob.get(f"/runs/{run['id']}"))["steers"]) == 1
    await users.bob.post(f"/runs/{run['id']}/resume")  # asking again gives it more room
    await until(users.bob, run["id"], "completed")


async def test_live_sessions_feed(users, ws, settings):
    settings(mock_step_delay_ms=300)
    ids = []
    for title in ("one", "two", "three"):
        branch = await fork(users.bob, ws, title)
        ids.append((await start(users.bob, branch))["id"])
    page = await users.sam.get(f"{ws.path}/runs", params={"limit": 2})
    rest = await users.sam.get(f"{ws.path}/runs", params={"limit": 2, "cursor": page["next_cursor"]})
    items = [*page["items"], *rest["items"]]
    assert [i["id"] for i in items] == ids[::-1] and rest["next_cursor"] is None
    assert items[0]["branch_title"] == "three" and items[0]["domain_role"] == "backend"
    assert items[0]["current_step_type"] == "plan" and items[0]["open_alerts"] == 0
    for run_id in ids:
        await users.bob.post(f"/runs/{run_id}/cancel")
    assert (await users.sam.get(f"{ws.path}/runs"))["items"] == []
    assert len((await users.sam.get(f"{ws.path}/runs", params={"status": "all"}))["items"]) == 3


async def test_prompt_layers_hold_sorted_contracts_and_stay_stable(users, ws):
    await add_contract(ws, "POST /api/v1/login")
    await add_contract(ws, "GET /api/v1/users")
    branch = await fork(users.bob, ws, "b")
    run = await until(users.bob, (await start(users.bob, branch))["id"], "completed")

    async def layers(**extra):
        async with session_scope() as db:
            row = await db.get_one(Branch, uuid.UUID(branch["id"]))
            return build_plan(
                await context_ancestry(db, row),
                fork_message_id=row.fork_message_id,
                is_main=False,
                workspace_context="Docs",
                contracts=await prompt_context(db, uuid.UUID(ws.id)),
                names={},
                **extra,
            )

    first = await layers(instruction="step one", alerts="- something is broken")
    second = await layers(instruction="step two")
    assert first.system_text == second.system_text and first.shared == second.shared
    context = first.workspace_context
    assert context.index("GET /api/v1/users") < context.index("POST /api/v1/login") < context.index("Docs")
    assert first.volatile[-1].content == "step one" and "open_drift_alerts" in first.volatile[-2].content
    assert first.volatile[:-2] == second.volatile[:-1]
    # Within one run only the first step writes the cached prefix; steps after it read it.
    usage = [s["token_usage"] for s in run["steps"] if s["token_usage"].get("model")]
    assert [u["cache_write_tokens"] for u in usage[1:]] == [0, 0] and usage[1]["cache_read_tokens"] > 0


async def test_main_ledger_change_is_not_in_the_past_messages(users, ws):
    """Contracts live in layer 2 only, so changing one never rewrites a stored message."""
    branch = await fork(users.bob, ws, "b")
    await until(users.bob, (await start(users.bob, branch))["id"], "completed")
    rows = await sql(
        "SELECT id, parent_message_id, content FROM messages WHERE branch_id = :b ORDER BY id", b=branch["id"]
    )
    await add_contract(ws)
    assert rows == await sql(
        "SELECT id, parent_message_id, content FROM messages WHERE branch_id = :b ORDER BY id", b=branch["id"]
    )


def test_unreadable_work_is_never_half_applied():
    good = '```cowo\n{"contracts": [], "files": [], "done": true}\n```'
    assert parse_work("just words") == parse_work("") and not parse_work("just words").unreadable
    assert not parse_work(good).unreadable
    for bad in (
        "```cowo\n{not json}\n```",
        '```cowo\n{"contracts": [], "surprise": 1}\n```',
        '```cowo\n{"contracts": [{"contract_type"',  # cut off by the output limit
        '```cowo\n{"files": [{"path": "../../etc/passwd", "content": "x"}]}\n```',
        good + '\n```cowo\n{"files": "nope"}\n```',
    ):
        work = parse_work(bad)
        assert work.unreadable and work.block.contracts == [] and work.block.files == []


def test_a_fresh_run_plans_and_a_spent_one_stops():
    assert next_step(Situation([], False, 0, 12)) == Next("plan")
    assert next_step(Situation([], False, 12, 12)) == Next("plan", out_of_steps=True)
