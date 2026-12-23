"""Shared test helpers: SSE parsing, chat turns, WebSocket clients and fake provider transports."""

import asyncio
import contextlib
import json
import uuid

import httpx
import websockets
from sqlalchemy import text

from app.db.session import session_scope
from app.services.contracts.ledger import write_contract
from app.services.contracts.schemas import Proposal
from app.services.llm_router import http as llm_http


def parse_sse(raw: str) -> list[tuple[str, dict]]:
    events = []
    for block in raw.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and line[0] != ":")
        if "event" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


async def send_raw(api, branch_id: str, content: str, *, key: str | None = None, **body) -> httpx.Response:
    return await api.http.post(
        f"/branches/{branch_id}/messages/stream",
        json={"content": content, **body},
        headers={"Idempotency-Key": key or str(uuid.uuid4())},
    )


async def say(api, branch_id: str, content: str, **kw) -> dict:
    """Send a message and return {"text", "events", **done data}."""
    response = await send_raw(api, branch_id, content, **kw)
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[-1][0] == "done", events[-1]
    return {"text": "".join(d["text"] for e, d in events if e == "token"), "events": events, **events[-1][1]}


async def fork(api, ws, title: str = "topic", parent: str | None = None, **body) -> dict:
    return await api.post(f"{ws.path}/branches/{parent or ws.main}/fork", {"title": title, **body}, 201)


async def sql(statement: str, **params):
    async with session_scope() as db:
        result = await db.execute(text(statement), params)
        rows = [tuple(r) for r in result] if result.returns_rows else None
        await db.commit()
        return rows


async def scalar(statement: str, **params):
    return (await sql(statement, **params))[0][0]


async def wait_until(check, timeout: float = 5.0):
    """Poll an async predicate until it returns something truthy."""
    async with asyncio.timeout(timeout):
        while not (value := await check()):
            await asyncio.sleep(0.03)
        return value


class Socket:
    """A signed-in workspace WebSocket that records every event."""

    def __init__(self, server: str, ws, api):
        self.url = f"{server.replace('http', 'ws')}/api/v1/ws/workspaces/{ws.id}"
        self.api = api
        self.events: list[dict] = []

    async def __aenter__(self):
        self.socket = await websockets.connect(self.url, proxy=None)
        await self.socket.send(json.dumps({"type": "auth", "dev_user": self.api.email}))
        self.task = asyncio.create_task(self._read())
        await self.wait_for("ready")
        return self

    async def _read(self):
        with contextlib.suppress(websockets.ConnectionClosed):
            async for raw in self.socket:
                self.events.append(json.loads(raw))

    async def wait_for(self, kind: str) -> dict:
        async def found():
            return next((e for e in self.events if e["type"] == kind), None)

        return (await wait_until(found))["data"]

    async def __aexit__(self, *_):
        await self.socket.close()
        self.task.cancel()


@contextlib.asynccontextmanager
async def fake_providers(handler):
    """Route all model traffic to `handler(request) -> httpx.Response`. The SSRF guard still runs."""
    client = llm_http.build_client(httpx.MockTransport(handler))
    llm_http.set_client(client)
    try:
        yield
    finally:
        llm_http.set_client(None)
        await client.aclose()


def sse_response(*events: dict) -> httpx.Response:
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


def gemini_ok(text_: str = "Hello from Gemini", prompt: int = 50, output: int = 10) -> httpx.Response:
    return sse_response(
        {"candidates": [{"content": {"parts": [{"text": text_}]}}]},
        {
            "candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": prompt, "candidatesTokenCount": output},
        },
    )


# --- agent runs and contracts --------------------------------------------------------------------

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
