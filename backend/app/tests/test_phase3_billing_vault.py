import asyncio
import base64
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core import telemetry
from app.core.config import get_settings
from app.core.scrub import REDACTED, ScrubbingFormatter, scrub, scrub_text
from app.core.vault import unseal
from app.db.session import session_scope
from app.models import ApiKey
from app.services.billing import ledger
from app.services.chat import registry
from app.services.llm_router import router
from app.tests.conftest import ADMIN
from app.tests.helpers import (
    Socket,
    fake_providers,
    fork,
    gemini_ok,
    parse_sse,
    say,
    scalar,
    send_raw,
    sql,
    wait_until,
)

SECRETS = [
    "sk-proj-abcdefghij1234567890",
    "sk-ant-api03-abcdefghij1234567890",
    "sk-or-v1-abcdefghij1234567890",
    "ant-abcdefghij1234567890",
    "gsk_abcdefghij1234567890",
    "AIzaSyabcdefghij1234567890",
]


@pytest.fixture(autouse=True)
def clean_state():
    router.reset_breakers()


async def grant(users, ws, amount: int, mode: str = "reset", **kw):
    return await users.alice.post(
        f"/admin/workspaces/{ws.id}/grant-credits",
        {"amount_micro_usd": amount, "mode": mode},
        headers=ADMIN,
        **kw,
    )


async def pool(ws) -> tuple[int, int, int]:
    return (
        await sql(
            "SELECT pool_micro_usd, used_micro_usd, reserved_micro_usd FROM workspace_subscriptions WHERE workspace_id = :w",
            w=ws.id,
        )
    )[0]


async def estimate(users, ws) -> int:
    """The reservation one 'same prompt' turn makes on a fresh fork."""
    await say(users.bob, (await fork(users.bob, ws, "probe"))["id"], "same prompt")
    return await scalar(
        "SELECT amount_micro_usd FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'reserve'",
        w=ws.id,
    )


# --- credits --------------------------------------------------------------------------------------


async def test_ten_parallel_streams_on_a_pool_for_three(users, ws, settings):
    est = await estimate(users, ws)
    branches = [await fork(users.bob, ws, f"b{i}") for i in range(10)]
    await grant(users, ws, est * 3 + est // 2)
    settings(mock_token_delay_ms=15)  # keep the winners running while the losers ask
    people = [users.alice, users.bob, users.priya]

    lowest = []

    async def watch():
        while True:
            total, used, reserved = await pool(ws)
            lowest.append(total - used - reserved)
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    responses = await asyncio.gather(
        *(send_raw(people[i % 3], b["id"], "same prompt") for i, b in enumerate(branches))
    )
    watcher.cancel()
    assert sorted(r.status_code for r in responses) == [200] * 3 + [402] * 7
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 402} == {"POOL_EXHAUSTED"}
    assert min(lowest) >= 0
    total, used, reserved = await pool(ws)
    assert reserved == 0 and 0 < used <= total
    settled = "SELECT sum(amount_micro_usd), count(*) FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'settle'"
    charged, count = (await sql(settled, w=ws.id))[0]
    first = await scalar(
        "SELECT amount_micro_usd FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'settle' ORDER BY id LIMIT 1",
        w=ws.id,
    )
    assert count == 4 and charged - first == used  # the probe turn was before the reset
    # Refused turns left no message behind.
    stored = "SELECT count(*) FROM messages WHERE workspace_id = :w AND role = 'user'"
    assert await scalar(stored, w=ws.id) == 4


async def test_settlement_charges_reported_usage(users, ws):
    reply = await say(users.bob, ws.main, "hello")
    meta = reply["metadata"]
    expected = -(
        -(
            meta["input_tokens"] * 1_000_000
            + meta["cache_read_tokens"] * 100_000
            + meta["cache_write_tokens"] * 1_250_000
            + meta["output_tokens"] * 5_000_000
        )
        // 1_000_000
    )
    assert meta["cost_micro_usd"] == expected == (await pool(ws))[1]
    rows = await sql(
        "SELECT entry_type, idempotency_key, message_id::text, token_breakdown FROM credit_ledger "
        "WHERE workspace_id = :w AND entry_type IN ('reserve', 'settle') ORDER BY id",
        w=ws.id,
    )
    (_, reserve_key, *_), (kind, settle_key, message_id, breakdown) = rows
    assert (
        kind == "settle"
        and settle_key == f"{reserve_key}:close"
        and message_id == reply["assistant_message_id"]
    )
    assert breakdown["reserve_key"] == reserve_key and breakdown["output_tokens"] == meta["output_tokens"]
    billing = await users.alice.get(f"{ws.path}/billing")
    assert next(m for m in billing["by_member"] if m["user_id"] == users.bob.id)["used_micro_usd"] == expected
    assert next(b for b in billing["by_branch"] if b["branch_id"] == ws.main)["used_micro_usd"] == expected


async def test_replay_is_not_billed_twice(users, ws):
    key = str(uuid.uuid4())
    responses = await asyncio.gather(*(send_raw(users.bob, ws.main, "once", key=key) for _ in range(4)))
    codes = sorted(r.status_code for r in responses)
    assert codes[0] == 200 and set(codes) <= {200, 409}
    used = (await pool(ws))[1]
    replayed = parse_sse((await send_raw(users.bob, ws.main, "once", key=key)).text)
    assert replayed[-1][1]["replayed"] is True
    assert (await pool(ws))[1] == used
    assert await scalar("SELECT count(*) FROM messages WHERE workspace_id = :w", w=ws.id) == 2
    assert (
        await scalar(
            "SELECT count(*) FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'settle'", w=ws.id
        )
        == 1
    )


async def test_abort_settles_only_what_was_used(users, ws, settings):
    full = (await say(users.bob, (await fork(users.bob, ws, "a"))["id"], "same prompt"))["metadata"][
        "cost_micro_usd"
    ]
    before = (await pool(ws))[1]
    settings(mock_token_delay_ms=30)
    branch = (await fork(users.bob, ws, "b"))["id"]
    async with users.bob.http.stream(
        "POST",
        f"/branches/{branch}/messages/stream",
        json={"content": "same prompt"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    ) as response:
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                assert (await pool(ws))[2] > 0  # held while streaming
                break

    async def idle():
        return uuid.UUID(branch) not in registry.busy

    await wait_until(idle)
    _, used, reserved = await pool(ws)
    meta = (await users.bob.get(f"/branches/{branch}/messages"))["items"][-1]["metadata"]
    assert meta["aborted"] is True and reserved == 0
    assert used - before == meta["cost_micro_usd"] and 0 < meta["cost_micro_usd"] < full
    held = await sql("SELECT branch_reserved_micro_usd FROM branches WHERE id = :b", b=branch)
    assert held == [(0,)]


async def test_member_and_branch_caps(users, ws):
    est = await estimate(users, ws)
    await users.alice.patch(f"{ws.path}/members/{users.priya.id}", {"member_monthly_cap_micro_usd": est // 2})
    refused = await send_raw(users.priya, ws.main, "same prompt")
    assert (refused.status_code, refused.json()["error"]["code"]) == (402, "MEMBER_CAP_REACHED")
    assert (await pool(ws))[2] == 0  # the pool hold was rolled back with it
    assert (await send_raw(users.bob, ws.main, "same prompt")).status_code == 200  # neighbours unaffected

    branch = await fork(users.bob, ws, "capped")
    await users.bob.patch(f"/branches/{branch['id']}", {"branch_cap_micro_usd": 1}, 403)
    await users.alice.patch(f"/branches/{branch['id']}", {"branch_cap_micro_usd": est // 2})
    refused = await send_raw(users.bob, branch["id"], "same prompt")
    assert (refused.status_code, refused.json()["error"]["code"]) == (402, "BRANCH_CAP_REACHED")


async def test_quota_warning_at_80_percent_goes_to_the_member_only(users, ws, server):
    cap = 1_000_000
    await users.alice.patch(f"{ws.path}/members/{users.priya.id}", {"member_monthly_cap_micro_usd": cap})
    await sql(
        "UPDATE workspace_members SET member_period_used_micro_usd = :u WHERE workspace_id = :w AND user_id = :m",
        u=cap * 8 // 10 - 1,
        w=ws.id,
        m=users.priya.id,
    )
    async with Socket(server, ws, users.priya) as priya, Socket(server, ws, users.bob) as bob:
        await say(users.priya, ws.main, "crosses the line")
        assert await priya.wait_for("quota_warning") == {"scope": "member", "percent": 80}
        await say(users.priya, ws.main, "already warned")
        await asyncio.sleep(0.1)
        assert len([e for e in priya.events if e["type"] == "quota_warning"]) == 1
        assert not [e for e in bob.events if e["type"] == "quota_warning"]


async def test_reaper_releases_orphans_once(users, ws):
    async with session_scope() as db:
        await ledger.reserve(
            db,
            key="turn:orphan-" + ws.id,
            workspace_id=uuid.UUID(ws.id),
            user_id=uuid.UUID(users.bob.id),
            branch_id=uuid.UUID(ws.main),
            est_max=1000,
        )
        await db.commit()
    await ledger.release_orphans()
    assert (await pool(ws))[2] == 1000  # younger than ten minutes: left alone
    await sql(
        "UPDATE credit_ledger SET created_at = now() - interval '11 minutes' WHERE workspace_id = :w AND entry_type = 'reserve'",
        w=ws.id,
    )
    await asyncio.gather(ledger.release_orphans(), ledger.release_orphans())
    assert await pool(ws) == (5_000_000, 0, 0)
    assert await sql(
        "SELECT member_period_reserved_micro_usd FROM workspace_members WHERE workspace_id = :w AND user_id = :u",
        w=ws.id,
        u=users.bob.id,
    ) == [(0,)]
    assert (
        await scalar(
            "SELECT count(*) FROM credit_ledger WHERE workspace_id = :w AND entry_type = 'release'", w=ws.id
        )
        == 1
    )


async def test_period_rolls_over(users, ws):
    await say(users.bob, ws.main, "hello")
    await sql(
        "UPDATE workspace_subscriptions SET period_start = period_start - interval '65 days', "
        "period_end = period_end - interval '65 days', used_micro_usd = pool_micro_usd WHERE workspace_id = :w",
        w=ws.id,
    )
    reply = await say(users.bob, ws.main, "new month")
    assert await pool(ws) == (5_000_000, reply["metadata"]["cost_micro_usd"], 0)
    end = await scalar("SELECT period_end FROM workspace_subscriptions WHERE workspace_id = :w", w=ws.id)
    assert datetime.now(UTC) < end <= datetime.now(UTC) + timedelta(days=30)


async def test_admin_grant(users, ws, settings):
    path, body = f"/admin/workspaces/{ws.id}/grant-credits", {"amount_micro_usd": 1000, "mode": "topup"}
    await users.alice.post(path, body, 403)
    await users.alice.post(path, body, 403, headers={"X-Admin-Secret": "wrong"})
    key = str(uuid.uuid4())
    results = await asyncio.gather(*(users.alice.post(path, body, headers=ADMIN, key=key) for _ in range(5)))
    assert {r["pool_micro_usd"] for r in results} == {5_001_000}
    await users.alice.post(path, {"amount_micro_usd": 5}, 422, headers=ADMIN, key=key)
    await users.alice.post(path, {"amount_micro_usd": -5}, 422, headers=ADMIN)
    settings(admin_api_secret=SecretStr(""))
    await users.alice.post(path, body, 503, headers={"X-Admin-Secret": ""})


async def test_downgrade_when_the_pool_is_low(users, ws):
    await users.alice.patch(f"{ws.path}/billing/mode", {"allow_downgrade_on_low_credits": True})
    assert (await say(users.bob, ws.main, "a"))["metadata"]["model"] == "mock-standard"
    await sql(
        "UPDATE workspace_subscriptions SET used_micro_usd = pool_micro_usd * 9 / 10 WHERE workspace_id = :w",
        w=ws.id,
    )
    meta = (await say(users.bob, ws.main, "b"))["metadata"]
    assert meta["model"] == "mock-lite" and meta["downgraded"] is True


# --- BYOK -----------------------------------------------------------------------------------------


async def test_three_billing_modes(users, ws):
    used_keys = []

    def handler(request: httpx.Request):
        used_keys.append(request.headers["x-goog-api-key"])
        return gemini_ok()

    team, own = "AIza-team-key-1234567890", "AIza-bobs-key-1234567890"
    await users.bob.post(
        f"{ws.path}/keys", {"scope": "workspace", "provider": "gemini", "api_key": team}, 403
    )
    await users.alice.post(
        f"{ws.path}/keys", {"scope": "workspace", "provider": "gemini", "api_key": team}, 201
    )
    await users.bob.post(f"{ws.path}/keys", {"scope": "user", "provider": "gemini", "api_key": own}, 201)
    async with fake_providers(handler):
        await users.alice.patch(f"{ws.path}/billing/mode", {"billing_mode": "workspace_byok"})
        reply = await say(users.priya, ws.main, "team key")
        await users.alice.patch(f"{ws.path}/billing/mode", {"billing_mode": "user_byok"})
        await say(users.bob, ws.main, "my key")
        missing = await send_raw(users.priya, ws.main, "no key")
    assert used_keys == [team, own]
    assert missing.json()["error"]["code"] == "BYOK_KEY_MISSING"
    assert reply["metadata"]["billing_mode_used"] == "workspace_byok"
    assert await pool(ws) == (5_000_000, 0, 0)  # BYOK never debits credits
    billing = await users.alice.get(f"{ws.path}/billing")
    estimates = {m["display_name"]: m["byok_estimated_micro_usd"] for m in billing["by_member"]}
    assert estimates["Priya"] > 0 and estimates["Bob"] > 0 and estimates["Sam"] == 0


async def test_empty_pool_falls_back_to_the_team_key(users, ws):
    await say(users.bob, ws.main, "before")
    await grant(users, ws, 1)
    assert (await send_raw(users.bob, ws.main, "x")).status_code == 402
    await users.alice.patch(f"{ws.path}/billing/mode", {"fallback_to_byok": True})
    assert (await send_raw(users.bob, ws.main, "x")).json()["error"]["code"] == "POOL_EXHAUSTED"  # no key yet
    await users.alice.post(
        f"{ws.path}/keys",
        {"scope": "workspace", "provider": "gemini", "api_key": "AIza-team-key-1234567890"},
        201,
    )
    async with fake_providers(lambda r: gemini_ok("rescued")):
        reply = await say(users.bob, ws.main, "after")
    assert reply["text"] == "rescued" and reply["metadata"]["billing_mode_used"] == "workspace_byok"
    contents = [m["content"] for m in (await users.bob.get(f"/branches/{ws.main}/messages"))["items"]]
    assert contents[0] == "before" and contents[-1] == "rescued" and len(contents) == 4


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (401, {}, "BYOK_INVALID_KEY_401"),
        (429, {}, "BYOK_RATE_LIMIT_429"),
        (429, {"error": {"code": "insufficient_quota"}}, "BYOK_OUT_OF_CREDIT"),
    ],
)
async def test_byok_errors_are_distinct(users, ws, settings, status, body, code):
    settings(llm_max_retries=0)
    await users.alice.post(
        f"{ws.path}/keys", {"scope": "workspace", "provider": "openai", "api_key": SECRETS[0]}, 201
    )
    await users.alice.patch(f"{ws.path}/billing/mode", {"billing_mode": "workspace_byok"})
    async with fake_providers(lambda r: httpx.Response(status, json=body)):
        event, data = parse_sse((await send_raw(users.bob, ws.main, "hi")).text)[-1]
    assert (event, data["code"]) == ("error", code)


async def test_keys_are_encrypted_masked_and_bound_to_their_row(users, ws, settings):
    secret = SECRETS[1]
    created = await users.bob.post(
        f"{ws.path}/keys", {"scope": "user", "provider": "anthropic", "api_key": secret}, 201
    )
    assert created["last4"] == secret[-4:] and secret not in json.dumps(created)
    assert await users.alice.get(f"{ws.path}/keys") == []  # not even the owner sees Bob's key
    await users.alice.delete(f"{ws.path}/keys/{created['id']}", 404)
    assert secret not in json.dumps(await users.bob.get(f"{ws.path}/keys"))
    assert secret not in json.dumps(await users.alice.get(f"{ws.path}/audit"))
    dump = await sql(
        "SELECT encode(ciphertext, 'escape'), last4 FROM api_keys WHERE id = :i", i=created["id"]
    )
    assert secret not in str(dump)

    async with session_scope() as db:
        row = await db.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(created["id"])))
        assert await unseal(db, row) == secret and len(row.nonce) == 12
        # Rotation: the old key still decrypts, and the row moves to the new version.
        old = base64.b64encode(b"k" * 32).decode()
        settings(
            key_vault_master_key=SecretStr(base64.b64encode(b"n" * 32).decode()),
            key_vault_key_version=2,
            key_vault_previous_keys=SecretStr(f"1:{old}"),
        )
        assert await unseal(db, row) == secret and row.key_version == 2
        settings(key_vault_previous_keys=SecretStr(""))
        assert await unseal(db, row) == secret
        # A ciphertext moved to another owner must not decrypt.
        row.owner_user_id = uuid.UUID(users.priya.id)
        with pytest.raises(Exception, match="BYOK_KEY_UNREADABLE"):
            await unseal(db, row)


async def test_key_replace_verify_and_validation_errors_do_not_echo(users, ws):
    path = f"{ws.path}/keys"
    for value in ("AIza-first-key-1234567890", "AIza-second-key-123456789"):
        await users.bob.post(path, {"scope": "user", "provider": "gemini", "api_key": value}, 201)
    (row,) = await users.bob.get(path)
    assert row["last4"] == "6789"
    async with fake_providers(lambda r: httpx.Response(200, json={"models": []})):
        assert (await users.bob.post(f"{path}/{row['id']}/verify"))["last_verified_at"]
    async with fake_providers(
        lambda r: httpx.Response(400, json={"error": {"message": "API key not valid"}})
    ):
        error = await users.bob.post(f"{path}/{row['id']}/verify", None, 422)
    assert error["error"]["code"] == "BYOK_INVALID_KEY_401"
    bad = await users.bob.post(path, {"scope": "user", "provider": "nope", "api_key": SECRETS[0]}, 422)
    assert SECRETS[0] not in json.dumps(bad)


async def test_leaving_deletes_personal_keys(users, ws):
    await users.bob.post(
        f"{ws.path}/keys", {"scope": "user", "provider": "gemini", "api_key": SECRETS[5]}, 201
    )
    await users.alice.delete(f"{ws.path}/members/{users.bob.id}")
    assert await scalar("SELECT count(*) FROM api_keys WHERE workspace_id = :w", w=ws.id) == 0


# --- scrubbing ------------------------------------------------------------------------------------


@pytest.mark.parametrize("secret", SECRETS)
def test_scrubber_covers_logs_tracebacks_and_sentry(secret):
    assert secret not in scrub_text(f"failed with {secret}, retrying")
    record = logging.LogRecord("x", logging.ERROR, "f", 1, "key=%s", (secret,), None)
    try:
        raise RuntimeError(f"bad key {secret}")
    except RuntimeError as exc:
        record.exc_info = (type(exc), exc, exc.__traceback__)
    assert secret not in ScrubbingFormatter().format(record)

    event = {
        "message": f"boom {secret}",
        "request": {
            "headers": {"Authorization": f"Bearer {secret}", "X-Admin-Secret": "hunter2"},
            "data": {"api_key": secret},
            "cookies": "s=1",
        },
        "exception": {
            "values": [
                {"value": secret, "stacktrace": {"frames": [{"vars": {"k": secret, "password": "hunter2"}}]}}
            ]
        },
        "breadcrumbs": [{"data": {"headers": [["Cookie", "hunter2"]]}}],
        "extra": {"output_tokens": 12, "nested": [{"client_secret": "hunter2"}]},
    }
    sent = telemetry.before_send(event)
    dumped = json.dumps(sent)
    assert secret not in dumped and "hunter2" not in dumped
    assert sent["extra"]["output_tokens"] == 12


def test_scrub_keeps_ordinary_data():
    data = {
        "token_count": 5,
        "title": "ask-me-anything about task-force",
        "cache_read_tokens": 3,
        "token": "abc",
    }
    assert scrub(data) == {**data, "token": REDACTED}


async def test_provider_errors_do_not_leak_keys_into_logs(users, ws, caplog):
    secret = SECRETS[0]
    await users.alice.post(
        f"{ws.path}/keys", {"scope": "workspace", "provider": "openai", "api_key": secret}, 201
    )
    await users.alice.patch(f"{ws.path}/billing/mode", {"billing_mode": "workspace_byok"})
    with caplog.at_level(logging.DEBUG):
        async with fake_providers(
            lambda r: httpx.Response(401, text=f"Incorrect API key provided: {secret}")
        ):
            response = await send_raw(users.bob, ws.main, "hi")
    formatter = ScrubbingFormatter()
    assert secret not in response.text
    assert secret not in "\n".join(formatter.format(r) for r in caplog.records)


def test_sentry_starts_with_a_dsn_and_sends_no_secrets(monkeypatch):
    """Uses the real SDK, with only its network transport replaced."""
    import sentry_sdk
    from sentry_sdk.transport import Transport

    sent: list[str] = []

    class Capture(Transport):
        def capture_envelope(self, envelope):
            sent.append(envelope.serialize().decode())

    real_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: real_init(transport=Capture, **options))
    secret = "sk-" + "a1B2" * 8
    settings = get_settings().model_copy(
        update={"sentry_dsn": SecretStr("https://key@o1.ingest.sentry.io/1")}
    )
    try:
        assert telemetry.init_sentry(settings)
        try:
            local_value = f"local {secret}"
            raise RuntimeError(f"provider refused {secret}")
        except RuntimeError as exc:
            sentry_sdk.capture_exception(exc)
        sentry_sdk.flush()
        assert "provider refused" in "".join(sent)
        assert secret not in "".join(sent) and local_value not in "".join(sent)
    finally:
        sentry_sdk.get_client().close()
        real_init()
