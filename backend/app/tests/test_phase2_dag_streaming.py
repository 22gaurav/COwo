import asyncio
import itertools
import json
import time
import uuid

import httpx
import pytest
import websockets
from sqlalchemy import select

from app.db.session import session_scope
from app.models import Branch, Message
from app.services.chat import registry
from app.services.dag.ancestry import branch_delta, context_ancestry
from app.services.dag.branches import append_message, lock_branch
from app.services.llm_router import catalog, demo_limits, prompt, router
from app.services.llm_router import http as llm_http
from app.services.llm_router.providers import AnthropicProvider, GeminiProvider, OpenAICompatibleProvider
from app.services.llm_router.types import (
    LLMRequest,
    PromptMessage,
    PromptPlan,
    ProviderError,
    TextDelta,
    Usage,
)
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
    sse_response,
    wait_until,
)


@pytest.fixture(autouse=True)
def clean_state():
    router.reset_breakers()
    demo_limits.reset_bursts()


async def load(branch_id: str) -> Branch:
    async with session_scope() as db:
        return await db.get_one(Branch, uuid.UUID(branch_id))


# --- DAG ------------------------------------------------------------------------------------------


async def test_fork_is_o1_and_cte_returns_exact_order(users, ws):
    for i in range(3):
        await say(users.alice, ws.main, f"main {i}")
    before = await scalar("SELECT count(*) FROM messages WHERE workspace_id = :w", w=ws.id)
    branch = await fork(users.bob, ws)
    nested = await fork(users.bob, ws, "nested", parent=branch["id"])
    assert await scalar("SELECT count(*) FROM messages WHERE workspace_id = :w", w=ws.id) == before == 6

    await say(users.bob, nested["id"], "nested 0")
    await say(users.alice, ws.main, "main later")  # must not leak into the fork
    async with session_scope() as db:
        chain = await context_ancestry(db, await load(nested["id"]))
        delta = await branch_delta(db, await load(nested["id"]))
    assert [m.content for m in chain if m.role == "user"] == ["main 0", "main 1", "main 2", "nested 0"]
    assert [m.role for m in chain] == ["user", "assistant"] * 4
    assert all(child.parent_message_id == parent.id for parent, child in itertools.pairwise(chain))
    assert [m.role for m in delta] == ["user", "assistant"] and delta[0].content == "nested 0"


async def test_context_stops_at_compaction_and_depth_cap_but_history_does_not(users, ws):
    async with session_scope() as db:
        branch = await lock_branch(db, uuid.UUID(ws.main))
        for i in range(210):
            await append_message(db, branch, role="user", content=f"m{i}")
        await db.commit()
        capped = await context_ancestry(db, branch)
        assert len(capped) == 200 and capped[0].content == "m10" and capped[-1].content == "m209"
        branch = await lock_branch(db, branch.id)
        await append_message(db, branch, role="compaction", content="summary")
        await append_message(db, branch, role="user", content="after")
        await db.commit()
        assert [m.content for m in await context_ancestry(db, branch)] == ["summary", "after"]

    contents, cursor = [], None
    while True:
        params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        page = await users.sam.get(f"/branches/{ws.main}/messages", params=params)
        contents = [m["content"] for m in page["items"]] + contents
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert contents == [f"m{i}" for i in range(210)] + ["summary", "after"]


async def test_fork_from_an_older_message(users, ws):
    first = await say(users.alice, ws.main, "one")
    await say(users.alice, ws.main, "two")
    branch = await fork(users.bob, ws, from_message_id=first["assistant_message_id"])
    page = await users.bob.get(f"/branches/{branch['id']}/messages")
    assert next(m["content"] for m in page["items"]) == "one" and len(page["items"]) == 2
    other = await fork(users.bob, ws, "other")
    stray = await say(users.bob, other["id"], "stray")
    await users.bob.post(
        f"{ws.path}/branches/{ws.main}/fork",
        {"title": "x", "from_message_id": stray["user_message_id"]},
        422,
    )


async def test_fork_replay_and_branch_limit(users, ws):
    body, key = {"title": "once"}, str(uuid.uuid4())
    path = f"{ws.path}/branches/{ws.main}/fork"
    both = await asyncio.gather(*(users.bob.post(path, body, 201, key=key) for _ in range(5)))
    assert len({b["id"] for b in both}) == 1
    await users.bob.post(path, {"title": "different"}, 422, key=key)
    await sql("UPDATE workspace_subscriptions SET max_active_branches = 3 WHERE workspace_id = :w", w=ws.id)
    results = await asyncio.gather(
        *(
            users.bob.http.post(path, json={"title": f"b{i}"}, headers={"Idempotency-Key": f"limit-key-{i}"})
            for i in range(6)
        )
    )
    assert sorted(r.status_code for r in results) == [201, 201, 409, 409, 409, 409]


# --- streaming ------------------------------------------------------------------------------------


async def test_stream_events_and_replay(users, ws):
    key = str(uuid.uuid4())
    first = await send_raw(users.bob, ws.main, "hello", key=key)
    events = parse_sse(first.text)
    assert [e for e, _ in events][-2:] == ["usage", "done"] and events[0][0] == "token"
    text = "".join(d["text"] for e, d in events if e == "token")
    assert "hello" in text

    again = parse_sse((await send_raw(users.bob, ws.main, "hello", key=key)).text)
    assert again[0][1] == {"text": text, "replayed": True}
    assert again[-1][1]["assistant_message_id"] == events[-1][1]["assistant_message_id"]
    assert len((await users.bob.get(f"/branches/{ws.main}/messages"))["items"]) == 2

    assert (await send_raw(users.bob, ws.main, "changed", key=key)).status_code == 422
    # Keys belong to a person: the same string from someone else is a new request.
    assert (await send_raw(users.alice, ws.main, "hello", key=key)).status_code == 200
    missing = await users.bob.http.post(f"/branches/{ws.main}/messages/stream", json={"content": "x"})
    assert missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_viewer_cannot_write(users, ws):
    assert (await send_raw(users.sam, ws.main, "hi")).status_code == 403
    await users.sam.post(f"{ws.path}/branches/{ws.main}/fork", {"title": "x"}, 403)


async def test_client_disconnect_cancels_upstream_and_keeps_partial_text(users, ws, settings):
    settings(mock_token_delay_ms=30)
    async with users.bob.http.stream(
        "POST",
        f"/branches/{ws.main}/messages/stream",
        json={"content": "long answer please"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    ) as response:
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                break  # first token seen, now close the tab

    async def idle():
        return uuid.UUID(ws.main) not in registry.busy

    await wait_until(idle, 3)
    reply = (await users.bob.get(f"/branches/{ws.main}/messages"))["items"][-1]
    assert reply["role"] == "assistant" and reply["metadata"]["aborted"] is True
    assert 0 < len(reply["content"]) < 200
    assert reply["metadata"]["output_tokens"] < 60
    assert (await say(users.bob, ws.main, "continue"))["metadata"]["aborted"] is False


async def test_one_reply_at_a_time_per_branch(users, ws, settings):
    settings(mock_token_delay_ms=10)
    results = await asyncio.gather(*(send_raw(users.bob, ws.main, f"m{i}") for i in range(3)))
    assert sorted(r.status_code for r in results) == [200, 409, 409]
    assert {r.json()["error"]["code"] for r in results if r.status_code == 409} == {"BRANCH_BUSY"}


async def test_removing_a_member_stops_their_stream(users, ws, settings):
    settings(mock_token_delay_ms=40)
    task = asyncio.create_task(send_raw(users.bob, ws.main, "still going"))

    async def busy():
        return uuid.UUID(ws.main) in registry.turns

    await wait_until(busy)
    await users.alice.delete(f"{ws.path}/members/{users.bob.id}")
    done = parse_sse((await task).text)[-1]
    assert done[0] == "done" and done[1]["metadata"]["aborted"] is True


# --- prompt cache layers --------------------------------------------------------------------------


async def test_prompt_layers_are_stable_and_cached(users, ws):
    await users.alice.patch(ws.path, {"shared_context": "Budget is <zero>."})
    await say(users.alice, ws.main, "shared history")
    branch = await fork(users.bob, ws)
    first = await say(users.bob, branch["id"], "q1")
    second = await say(users.bob, branch["id"], "q2")
    assert first["metadata"]["cache_write_tokens"] > 0
    assert second["metadata"]["cache_write_tokens"] == 0 and second["metadata"]["cache_read_tokens"] > 0
    # Another branch from the same point shares the same prefix.
    sibling = await fork(users.priya, ws, "sibling", parent=ws.main)
    assert (await say(users.priya, sibling["id"], "q"))["metadata"]["cache_write_tokens"] == 0

    async with session_scope() as db:
        row = await load(branch["id"])
        chain = await context_ancestry(db, row)
    names = {uuid.UUID(users.bob.id): "Bob", uuid.UUID(users.alice.id): "Alice"}

    def plan(messages, tools=()):
        return prompt.build_plan(
            messages,
            fork_message_id=row.fork_message_id,
            is_main=False,
            workspace_context="Budget is <zero>.",
            names=names,
            tools=tools,
        )

    short, long = plan(chain[:3]), plan(chain)
    assert (short.system_text, short.shared) == (long.system_text, long.shared)
    assert next(m.content for m in long.shared) == "[Alice] shared history"
    assert "&lt;zero&gt;" in long.workspace_context
    assert [m.content for m in long.volatile if m.role == "user"] == ["[Bob] q1", "[Bob] q2"]
    assert [t["name"] for t in plan(chain, ({"name": "b"}, {"name": "a"})).tools] == ["a", "b"]


async def test_model_switch_marks_the_cache_cold(users, ws):
    branch = await fork(users.bob, ws)
    await say(users.bob, branch["id"], "one")
    await users.bob.patch(f"/branches/{branch['id']}", {"model_provider": "mock", "model_name": "mock-lite"})
    assert (await say(users.bob, branch["id"], "two"))["metadata"]["cache_cold_reason"] == "model_switched"
    assert "cache_cold_reason" not in (await say(users.bob, branch["id"], "three"))["metadata"]
    await users.bob.patch(f"/branches/{branch['id']}", {"model_provider": "mock", "model_name": "nope"}, 422)


# --- providers ------------------------------------------------------------------------------------

PLAN = PromptPlan(
    system="sys",
    workspace_context="docs",
    shared=(PromptMessage("user", "a"), PromptMessage("assistant", "b")),
    volatile=(PromptMessage("user", "c"),),
)


async def run(provider, model, request=None):
    request = request or LLMRequest(PLAN, 100, cache_key="k")
    text, usage, finish = "", None, None
    async for event in provider.stream(request, model, "KEY"):
        if isinstance(event, TextDelta):
            text += event.text
        elif hasattr(event, "usage"):
            usage = event.usage
        else:
            finish = event.reason
    return text, usage, finish


async def test_anthropic_wire_format():
    seen = {}

    def handler(request: httpx.Request):
        seen.update(url=str(request.url), headers=request.headers, body=json.loads(request.content))
        return sse_response(
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 5,
                        "cache_read_input_tokens": 7,
                        "cache_creation_input_tokens": 3,
                        "output_tokens": 1,
                    }
                },
            },
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hidden"}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}},
        )

    async with fake_providers(handler):
        assert await run(AnthropicProvider(), "claude-opus-5-6") == ("Hi", Usage(5, 7, 3, 9), "stop")
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"]["x-api-key"] == "KEY"
    body = seen["body"]
    assert "cache_control" not in body["system"][0] and "cache_control" in body["system"][1]
    assert "cache_control" in body["messages"][1]["content"][0]  # the end of layer 3
    assert "cache_control" not in body["messages"][2]["content"][0]
    assert not {"temperature", "top_p", "top_k"} & body.keys()


async def test_openai_and_gemini_wire_formats():
    seen = []

    def handler(request: httpx.Request):
        seen.append((str(request.url), request.headers, json.loads(request.content)))
        if request.url.host == "generativelanguage.googleapis.com":
            return gemini_ok("Hey", 50, 10)
        return sse_response(
            {"choices": [{"delta": {"content": "Yo"}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}]},
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 4,
                    "prompt_tokens_details": {"cached_tokens": 15},
                },
            },
        )

    async with fake_providers(handler):
        assert await run(OpenAICompatibleProvider("openai", "/v1"), "m") == (
            "Yo",
            Usage(5, 15, 0, 4),
            "length",
        )
        assert await run(GeminiProvider(), "gemini-3.1-flash-lite") == ("Hey", Usage(50, 0, 0, 10), "stop")
    openai, gemini = seen
    assert openai[0] == "https://api.openai.com/v1/chat/completions"
    assert openai[2]["messages"][0] == {"role": "system", "content": "sys\n\ndocs"}
    assert "KEY" not in gemini[0] and gemini[1]["x-goog-api-key"] == "KEY"
    assert [c["role"] for c in gemini[2]["contents"]] == ["user", "model", "user"]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/v1/chat/completions",
        "http://api.openai.com/v1/models",
        "https://api.openai.com.evil.example/",
        "https://api.openai.com@evil.example/",
        "https://user:pw@api.openai.com/",
        "https://api.openai.com:8443/",
        "http://169.254.169.254/latest/meta-data",
        "https://localhost/",
    ],
)
async def test_ssrf_guard_rejects_unofficial_hosts(url):
    reached = []
    client = llm_http.build_client(httpx.MockTransport(lambda r: reached.append(r) or httpx.Response(200)))
    with pytest.raises(llm_http.BlockedHostError):
        await client.get(url)
    assert reached == [] and client.follow_redirects is False
    await client.aclose()


def test_openrouter_is_limited_to_free_models():
    assert catalog.is_free_openrouter_model("x/y:free") and catalog.is_free_openrouter_model(
        "openrouter/free"
    )
    assert not catalog.is_free_openrouter_model("anthropic/claude-opus-5-6")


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


async def test_free_chain_falls_back_in_order(users, ws, free_chain):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if "googleapis" in request.url.host:
            return httpx.Response(429, json={"error": {"message": "quota"}})
        if "groq" in request.url.host:
            return httpx.Response(503)
        return sse_response({"choices": [{"delta": {"content": "from openrouter"}, "finish_reason": "stop"}]})

    async with fake_providers(handler):
        reply = await say(users.bob, ws.main, "hi")
    assert reply["text"] == "from openrouter"
    # A 429 moves on at once, a 5xx is retried first.
    assert calls == ["generativelanguage.googleapis.com", "api.groq.com", "api.groq.com", "openrouter.ai"]
    assert reply["metadata"]["is_demo_free_tier"] is True and reply["metadata"]["usage_estimated"] is True


async def test_no_retry_after_the_first_token_and_retry_endpoint(users, ws, free_chain):
    calls = []

    def broken(request):
        calls.append(request.url.host)
        return sse_response(
            {"candidates": [{"content": {"parts": [{"text": "partial"}]}}]},
            {"error": {"code": 503, "message": "x"}},
        )

    async with fake_providers(broken):
        events = parse_sse((await send_raw(users.bob, ws.main, "hi")).text)
    assert len(calls) == 1 and events[-1][0] == "error" and events[-1][1]["assistant_message_id"]

    async with fake_providers(
        lambda r: httpx.Response(400, json={"error": {"message": "API key not valid"}})
    ):
        failed = parse_sse((await send_raw(users.bob, ws.main, "again")).text)[-1]
    assert failed[1]["code"] == "PLATFORM_KEY_REJECTED" and failed[1]["assistant_message_id"] is None
    async with fake_providers(lambda r: gemini_ok("fine now")):
        reply = await say(users.bob, ws.main, "", retry_message_id=failed[1]["user_message_id"])
    assert reply["text"] == "fine now"
    contents = [m["content"] for m in (await users.bob.get(f"/branches/{ws.main}/messages"))["items"]]
    assert contents == ["hi", "partial", "again", "fine now"]


async def test_circuit_breaker_opens(settings):
    settings(llm_max_retries=0)
    candidate = router.Candidate(catalog.default_model("gemini"), "k")
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500)

    async with fake_providers(handler):
        for _ in range(8):
            with pytest.raises(ProviderError):
                await router.complete([candidate], LLMRequest(PLAN, 10))
        assert len(calls) == 5
        # Someone else's key is not affected by the platform's breaker.
        with pytest.raises(ProviderError):
            await router.complete(
                [router.Candidate(candidate.spec, "k", key_scope="key-1")], LLMRequest(PLAN, 10)
            )
        assert len(calls) == 6


async def test_demo_cap_blocks_turn_41_and_survives_restart(users, ws, free_chain):
    async with fake_providers(lambda r: gemini_ok()):
        for i in range(40):
            await say(users.bob, ws.main, f"turn {i}")
        demo_limits.reset_bursts()  # what a restart would clear
        blocked = await send_raw(users.bob, ws.main, "turn 40")
    assert blocked.status_code == 429
    assert blocked.json()["error"]["message"] == (
        "Daily free demo quota reached — wait until reset or paste your own free Gemini/API key in BYOK "
        "settings to continue."
    )
    assert await sql("SELECT turn_count FROM demo_usage_daily WHERE workspace_id = :w", w=ws.id) == [(40,)]
    assert len((await users.bob.get(f"/branches/{ws.main}/messages", params={"limit": 200}))["items"]) == 80


async def test_demo_burst_limit(users, ws, free_chain, settings):
    settings(demo_user_rpm=6)
    async with fake_providers(lambda r: gemini_ok()):
        codes = [(await send_raw(users.bob, ws.main, f"{i}")).status_code for i in range(7)]
        assert codes == [200] * 6 + [429]
        assert (await send_raw(users.priya, ws.main, "me too")).status_code == 200


# --- privacy and realtime -------------------------------------------------------------------------


async def test_private_branch_is_invisible_over_rest_and_websocket(users, ws, server):
    async with Socket(server, ws, users.alice) as alice, Socket(server, ws, users.bob) as bob:
        secret = await fork(users.bob, ws, "SECRET-TITLE", visibility="private")
        await say(users.bob, secret["id"], "SECRET-CONTENT")
        await users.bob.patch(f"/branches/{secret['id']}", {"title": "SECRET-RENAMED"})
        await bob.wait_for("branch_created")
        shared = await fork(users.bob, ws, "public")  # a visible event, to know Alice's socket is live
        assert (await alice.wait_for("branch_created"))["branch_id"] == shared["id"]
        await asyncio.sleep(0.1)
        leaked = json.dumps(alice.events)
        assert secret["id"] not in leaked and "SECRET" not in leaked

    for other in (users.alice, users.priya, users.sam):  # the workspace owner gets no exception
        await other.get(f"/branches/{secret['id']}", 403)
        await other.get(f"/branches/{secret['id']}/messages", 403)
        listing = await other.get(f"{ws.path}/branches")
        assert secret["id"] not in json.dumps(listing) and "SECRET" not in json.dumps(listing)
    await users.alice.post(f"{ws.path}/branches/{secret['id']}/fork", {"title": "x"}, 403)
    assert (await send_raw(users.alice, secret["id"], "x")).status_code == 403
    await users.alice.patch(f"/branches/{secret['id']}", {"title": "x"}, 403)
    assert "SECRET" not in json.dumps(await users.alice.get(f"{ws.path}/audit"))


async def test_sharing_a_private_branch_needs_confirmation(users, ws):
    secret = await fork(users.bob, ws, "mine", visibility="private")
    await users.bob.post(f"{ws.path}/branches/{secret['id']}/fork", {"title": "x", "visibility": "team"}, 409)
    child = await fork(users.bob, ws, "child", parent=secret["id"], visibility="private")
    error = await users.bob.patch(f"/branches/{child['id']}", {"visibility": "team"}, 409)
    assert error["error"]["code"] == "VISIBILITY_CONFIRMATION_REQUIRED"
    await users.bob.patch(
        f"/branches/{child['id']}", {"visibility": "team", "confirm_visibility_change": True}
    )
    # The parent stays private, and its existence is not revealed.
    assert (await users.alice.get(f"/branches/{child['id']}"))["parent_branch_id"] is None


async def test_cursor_cannot_read_another_branch(users, ws):
    from app.core.pagination import encode_cursor

    secret = await fork(users.bob, ws, "mine", visibility="private")
    await say(users.bob, secret["id"], "one")
    last = await say(users.bob, secret["id"], "two")
    async with session_scope() as db:
        message = await db.scalar(
            select(Message).where(Message.id == uuid.UUID(last["assistant_message_id"]))
        )
    await say(users.alice, ws.main, "public")
    cursor = encode_cursor(message.created_at, message.id)
    await users.alice.get(f"/branches/{ws.main}/messages", 400, params={"cursor": cursor})


async def test_websocket_auth_presence_and_revocation(users, ws, server):
    url = f"{server.replace('http', 'ws')}/api/v1/ws/workspaces/{ws.id}"

    async def close_code(first_message, **kw):
        async with websockets.connect(url, proxy=None, **kw) as socket:
            await socket.send(json.dumps(first_message))
            with pytest.raises(websockets.ConnectionClosed) as closed:
                while True:
                    await socket.recv()
            return closed.value.rcvd.code

    assert await close_code({"type": "auth", "dev_user": "nobody@demo.local"}) == 4401
    assert await close_code({"type": "hello"}) == 4401
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(url, proxy=None, origin="https://evil.example")

    async with Socket(server, ws, users.alice) as alice, Socket(server, ws, users.bob) as bob:

        async def both_online():
            return any(e["type"] == "presence" and len(e["data"]["online"]) == 2 for e in alice.events)

        await wait_until(both_online)
        await users.alice.delete(f"{ws.path}/members/{users.bob.id}")
        await asyncio.wait_for(bob.socket.wait_closed(), 3)
        assert bob.socket.close_code == 4403
        assert await close_code({"type": "auth", "dev_user": users.bob.email}) == 4403


async def test_websocket_outlives_its_token_only_when_renewed(users, ws, server, monkeypatch):
    from app.api import ws as ws_api
    from app.core.auth import Identity

    real = ws_api.authenticate

    async def short_lived(db, **who):
        return Identity((await real(db, **who)).user, expires_at=time.time() + 0.6)

    monkeypatch.setattr(ws_api, "authenticate", short_lived)
    async with Socket(server, ws, users.alice) as renewed, Socket(server, ws, users.bob) as silent:
        for _ in range(4):
            await asyncio.sleep(0.25)
            await renewed.socket.send(json.dumps({"type": "auth", "dev_user": users.alice.email}))
        await asyncio.wait_for(silent.socket.wait_closed(), 2)
        assert silent.socket.close_code == 4401
        assert renewed.socket.close_code is None
        # Nobody can turn an open connection into someone else's.
        await renewed.socket.send(json.dumps({"type": "auth", "dev_user": users.bob.email}))
        await asyncio.wait_for(renewed.socket.wait_closed(), 2)
        assert renewed.socket.close_code == 4403
