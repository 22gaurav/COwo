"""Phase 3: credits are reserved one agent step at a time, and a run that cannot pay waits for help."""

import asyncio
import uuid

import httpx
import pytest

from app.services.billing import ledger
from app.services.llm_router import demo_limits, router
from app.tests.helpers import fake_providers, fork, gemini_ok, kinds, scalar, sql, start, until, wait_until
from app.tests.test_phase3_billing_vault import grant, pool

ENTRIES = "SELECT entry_type, amount_micro_usd, run_step_id, user_id FROM credit_ledger WHERE workspace_id = :w AND entry_type IN ('reserve', 'settle', 'release') ORDER BY id"


@pytest.fixture(autouse=True)
def clean_state():
    router.reset_breakers()
    demo_limits.reset_bursts()


async def test_each_model_step_is_reserved_and_settled_alone(users, ws):
    branch = await fork(users.bob, ws, "b")
    run = await until(users.bob, (await start(users.bob, branch))["id"], "completed")
    entries = await sql(ENTRIES, w=ws.id)
    paid = [s for s in run["steps"] if s["step_type"] in ("plan", "execute", "summary")]
    assert [e[0] for e in entries] == ["reserve", "settle"] * 3  # never more than one open hold
    assert [str(e[2]) for e in entries] == [s["id"] for s in paid for _ in range(2)]
    assert {str(e[3]) for e in entries} == {users.bob.id}
    costs = [s["token_usage"]["cost_micro_usd"] for s in paid]
    assert [e[1] for e in entries if e[0] == "settle"] == costs
    assert "cost_micro_usd" not in run["steps"][kinds(run).index("contract_check")]["token_usage"]
    _, used, reserved = await pool(ws)
    assert reserved == 0 and used == sum(costs)


async def _first_hold(users, ws) -> int:
    branch = await fork(users.bob, ws, "probe")
    await until(users.bob, (await start(users.bob, branch, "same goal"))["id"], "completed")
    return await scalar(
        "SELECT amount_micro_usd FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'reserve' ORDER BY id LIMIT 1",
        w=ws.id,
    )


async def test_ten_runs_on_a_pool_for_three_steps(users, ws, settings):
    hold = await _first_hold(users, ws)
    branches = [await fork(users.bob, ws, f"b{i}") for i in range(10)]
    await grant(users, ws, hold * 3 + hold // 2)
    settings(mock_step_delay_ms=1500)  # the winners are still busy when the others ask
    people = [users.alice, users.bob, users.priya]
    lowest = []

    async def watch():
        while True:
            total, used, reserved = await pool(ws)
            lowest.append(total - used - reserved)
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    answers = await asyncio.gather(
        *(
            people[i % 3].http.post(
                f"/branches/{b['id']}/runs",
                json={"goal": "same goal"},
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
            for i, b in enumerate(branches)
        )
    )
    assert sorted(a.status_code for a in answers) == [201] * 3 + [402] * 7
    refused = [a.json()["error"] for a in answers if a.status_code == 402]
    assert {e["code"] for e in refused} == {"POOL_EXHAUSTED"}
    for error in refused:
        run = await users.sam.get(f"/runs/{error['details']['run_id']}")
        assert run["status"] == "paused" and run["error_reason"] == "POOL_EXHAUSTED" and run["steps"] == []
    holds = {str(e[3]): e[1] for e in await sql(ENTRIES, w=ws.id) if e[0] == "reserve"}  # by driver
    winners = [a.json() for a in answers if a.status_code == 201]
    held = sum(holds[r["current_driver_id"]] for r in winners)
    assert (await pool(ws))[2] == held

    # Pausing gives the unused part of the hold back before the answer arrives.
    for run in winners:
        assert (await users.alice.post(f"/runs/{run['id']}/pause"))["status"] == "paused"
        held -= holds[run["current_driver_id"]]
        assert (await pool(ws))[2] == held
    watcher.cancel()
    assert min(lowest) >= 0

    # A refused run continues once there is money: nothing about it was lost.
    settings(mock_step_delay_ms=0)
    await grant(users, ws, hold * 100)
    waiting = refused[0]["details"]["run_id"]
    await users.alice.post(f"/runs/{waiting}/resume")
    assert (await until(users.bob, waiting, "completed"))["error_reason"] is None


async def test_pool_runs_dry_between_steps(users, ws):
    hold = await _first_hold(users, ws)
    await grant(users, ws, hold + hold // 20)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch, "same goal")  # the first step fits
    run = await until(users.bob, run["id"], "paused")
    assert run["error_reason"] == "POOL_EXHAUSTED" and run["steps"][0]["status"] == "completed"
    refused = await users.bob.post(f"/runs/{run['id']}/resume", None, 402)
    assert refused["error"]["code"] == "POOL_EXHAUSTED"
    assert (await pool(ws))[2] == 0


async def test_a_capped_driver_can_be_relieved(users, ws):
    hold = await _first_hold(users, ws)
    await users.alice.patch(
        f"{ws.path}/members/{users.priya.id}", {"member_monthly_cap_micro_usd": hold // 2}
    )
    branch = await fork(users.priya, ws, "b")
    error = (await start(users.priya, branch, "same goal", 402))["error"]
    assert error["code"] == "MEMBER_CAP_REACHED"
    run = await users.bob.get(f"/runs/{error['details']['run_id']}")
    assert run["error_reason"] == "MEMBER_CAP_REACHED"
    await users.bob.post(f"/runs/{run['id']}/claim", {"expected_state_version": run["state_version"]})
    done = await until(users.bob, run["id"], "completed")
    assert {s["actor_driver_id"] for s in done["steps"]} == {users.bob.id}

    await users.alice.patch(f"/branches/{branch['id']}", {"branch_cap_micro_usd": 1})
    assert (await start(users.bob, branch, "same goal", 402))["error"]["code"] == "BRANCH_CAP_REACHED"


async def test_interrupting_a_step_charges_what_it_used(users, ws, settings):
    settings(mock_token_delay_ms=20)
    branch = await fork(users.bob, ws, "b")
    run = await start(users.bob, branch)

    async def talking():
        steps = (await users.bob.get(f"/runs/{run['id']}"))["steps"]
        return len(steps[-1]["output_content"]) > 20

    await wait_until(talking)
    offered = await users.bob.post(
        f"/runs/{run['id']}/handoff",
        {"expected_state_version": run["state_version"], "target_user_id": users.priya.id},
    )
    usage = offered["steps"][-1]["token_usage"]
    reserve, settle = await sql(ENTRIES, w=ws.id)
    assert usage["aborted"] is True and 0 < usage["output_tokens"] < 60
    assert settle[0] == "settle" and settle[1] == usage["cost_micro_usd"] < reserve[1]
    assert (await pool(ws))[1:] == (settle[1], 0)


async def test_crashed_step_is_released_by_the_reaper(users, ws, settings):
    settings(mock_step_delay_ms=5000)
    from app.services.agent_runner.runner import runs

    run = await start(users.bob, await fork(users.bob, ws, "b"))
    drive = runs.drives[uuid.UUID(run["id"])]
    drive.task.cancel()
    await asyncio.wait({drive.task})
    assert (await pool(ws))[2] > 0
    await sql(
        "UPDATE credit_ledger SET created_at = created_at - interval '11 minutes' WHERE workspace_id = :w",
        w=ws.id,
    )
    await ledger.release_orphans()
    assert (await pool(ws))[1:] == (0, 0)
    assert [e[0] for e in await sql(ENTRIES, w=ws.id)] == ["reserve", "release"]


async def test_demo_cap_counts_agent_steps(users, ws, free_chain):
    await sql(
        "INSERT INTO demo_usage_daily (workspace_id, usage_date, turn_count) VALUES (:w, (now() AT TIME ZONE 'utc')::date, 38)",
        w=ws.id,
    )
    branch = await fork(users.bob, ws, "b")
    async with fake_providers(lambda r: gemini_ok('Done.\n```cowo\n{"done": true}\n```')):
        run = await start(users.bob, branch)  # steps 39 and 40 of the day
        run = await until(users.bob, run["id"], "paused")
        assert run["error_reason"] == "DEMO_DAILY_CAP"
        assert kinds(run) == ["plan", "execute", "contract_check"]
        refused = await users.bob.post(f"/runs/{run['id']}/resume", None, 429)
    assert refused["error"]["message"] == (
        "Daily free demo quota reached — wait until reset or paste your own free Gemini/API key in BYOK settings "
        "to continue."
    )
    assert await scalar("SELECT turn_count FROM demo_usage_daily WHERE workspace_id = :w", w=ws.id) == 40


async def test_a_run_waits_out_the_burst_limit(users, ws, free_chain, settings, monkeypatch):
    settings(demo_user_rpm=1)
    real, waits = demo_limits.check_burst, []

    def quick(user_id):
        try:
            real(user_id)
        except Exception as exc:
            waits.append(exc.details["retry_after_seconds"])
            exc.details["retry_after_seconds"] = 0.05
            demo_limits.reset_bursts()
            raise

    monkeypatch.setattr(demo_limits, "check_burst", quick)
    async with fake_providers(lambda r: gemini_ok('Done.\n```cowo\n{"done": true}\n```')):
        run = await start(users.bob, await fork(users.bob, ws, "b"))
        assert (await until(users.bob, run["id"], "completed", "paused"))["status"] == "completed"
    assert len(waits) == 2 and all(0 < w <= 61 for w in waits)
    # A step that was refused by the limit did not count towards the daily cap.
    assert await scalar("SELECT turn_count FROM demo_usage_daily WHERE workspace_id = :w", w=ws.id) == 3


async def test_a_driver_without_a_key_can_be_replaced(users, ws, settings):
    await users.alice.patch(f"{ws.path}/billing/mode", {"billing_mode": "user_byok"})
    branch = await fork(users.bob, ws, "b")
    error = (await start(users.bob, branch, expect=409))["error"]
    assert error["code"] == "BYOK_KEY_MISSING"
    run = await users.priya.get(f"/runs/{error['details']['run_id']}")
    assert run["status"] == "paused" and run["error_reason"] == "BYOK_KEY_MISSING"
    # Nobody may spend another person's key, not even by pressing Resume.
    await users.priya.post(f"/runs/{run['id']}/resume", None, 403)
    await users.priya.post(
        f"{ws.path}/keys", {"scope": "user", "provider": "gemini", "api_key": "AIza" + "x" * 30}, 201
    )
    async with fake_providers(lambda r: gemini_ok()):
        await users.priya.post(f"/runs/{run['id']}/claim", {"expected_state_version": run["state_version"]})
        done = await until(users.priya, run["id"], "completed")
    assert done["steps"][0]["token_usage"]["billing_mode_used"] == "user_byok"
    assert await sql(ENTRIES, w=ws.id) == []  # no team credits


async def test_a_bad_key_pauses_the_run(users, ws, free_chain):
    branch = await fork(users.bob, ws, "b")
    async with fake_providers(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}})):
        run = await start(users.bob, branch)
        run = await until(users.bob, run["id"], "paused")
    assert run["error_reason"] == "PLATFORM_KEY_REJECTED" and run["steps"][0]["status"] == "failed"
    assert (await pool(ws))[2] == 0
