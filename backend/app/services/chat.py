"""One chat turn: admission, streaming, and settlement.

The model call runs in its own task, detached from the HTTP request. When the browser goes away the task is
told to stop: it closes the upstream connection, stores what arrived, and settles the real usage. None of
that cleanup can be cancelled along with the request.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.idempotency import STREAM_LEASE, Idempotent
from app.core.ids import uuid7
from app.core.rbac import get_workspace, require_writable
from app.db.session import session_scope
from app.models import Branch, Message, User
from app.services.billing import ledger
from app.services.billing.resolver import authorize
from app.services.contracts.engine import alert_summary
from app.services.contracts.ledger import prompt_context
from app.services.dag.ancestry import context_ancestry
from app.services.dag.branches import append_message, is_main, lock_branch
from app.services.dag.compaction import compact_if_needed
from app.services.llm_router import demo_limits
from app.services.llm_router.prompt import build_plan, plan_tokens
from app.services.llm_router.types import LLMRequest
from app.services.model_call import ModelCall
from app.services.people import display_names
from app.services.realtime.hub import hub

logger = logging.getLogger(__name__)
KEEPALIVE_SECONDS = 15
DISCONNECT_POLL_SECONDS = 0.25
SENTINEL = None


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@dataclass
class Turn:
    """Everything the streaming task needs once admission has succeeded."""

    turn_id: uuid.UUID
    user_id: uuid.UUID
    branch: Branch
    user_message_id: uuid.UUID
    call: ModelCall
    ancestry: list[Message]
    idempotent: Idempotent
    queue: "asyncio.Queue[str | None]"

    @property
    def stop(self) -> asyncio.Event:
        return self.call.stop

    def emit(self, event: str, data: dict[str, Any]) -> None:
        self.queue.put_nowait(sse(event, data))


class TurnRegistry:
    """One writer at a time per branch, a reply or a running agent, which keeps each thread linear.
    In memory: single process."""

    def __init__(self) -> None:
        self.busy: dict[uuid.UUID, str] = {}
        self.turns: dict[uuid.UUID, Turn] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    def acquire(self, branch_id: uuid.UUID, writer: Literal["reply", "agent"] = "reply") -> None:
        if holder := self.busy.get(branch_id):
            raise AppError(
                409,
                "BRANCH_BUSY",
                "An agent is working in this thread. Steer it, or pause it first."
                if holder == "agent"
                else "A reply is already being written in this thread. Wait for it to end.",
            )
        self.busy[branch_id] = writer

    def release(self, branch_id: uuid.UUID) -> None:
        self.busy.pop(branch_id, None)
        self.turns.pop(branch_id, None)

    def start(self, turn: Turn) -> None:
        self.turns[turn.branch.id] = turn
        task = asyncio.create_task(run_turn(turn))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def stop_user(self, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
        for turn in self.turns.values():
            if turn.user_id == user_id and turn.branch.workspace_id == workspace_id:
                turn.stop.set()

    async def drain(self) -> None:
        """On shutdown, stop every reply and let each one store and settle itself."""
        for turn in list(self.turns.values()):
            turn.stop.set()
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=15)


registry = TurnRegistry()


async def admit(
    db: AsyncSession,
    *,
    branch: Branch,
    user: User,
    content: str,
    retry_message_id: uuid.UUID | None,
    idempotent: Idempotent,
) -> Turn:
    """Everything that may refuse the turn happens here, before the first SSE byte, so refusals keep their
    HTTP status. The user message, quota counters and credit reservation commit together or not at all."""
    workspace = await get_workspace(db, branch.workspace_id)
    branch = await db.get_one(Branch, branch.id, populate_existing=True)
    require_writable(branch)
    if retry_message_id is not None:
        last = await db.get(Message, retry_message_id)
        if last is None or last.id != branch.head_message_id or last.role != "user":
            raise AppError(409, "NOT_RETRYABLE", "Only the last message of a thread can be retried")

    ancestry = await context_ancestry(db, branch)
    turn_id = uuid7()
    # The prompt is sized before any row is locked. `draft` is not saved yet.
    draft = Message(role="user", content=content, author_id=user.id, meta={})
    prompt_messages = ancestry if retry_message_id else [*ancestry, draft]
    plan = build_plan(
        prompt_messages,
        fork_message_id=branch.fork_message_id,
        is_main=is_main(branch),
        workspace_context=workspace.shared_context,
        contracts=await prompt_context(db, workspace.id),
        alerts=await alert_summary(db, branch),
        names=await display_names(db, prompt_messages),
    )
    route = await authorize(
        db,
        workspace,
        key=f"turn:{turn_id}",
        user_id=user.id,
        branch_id=branch.id,
        provider=branch.model_provider,
        model=branch.model_name,
        input_tokens=plan_tokens(plan),
    )
    if route.is_demo_free_tier:
        await demo_limits.consume_daily_turn(db, workspace.id)
        demo_limits.check_burst(user.id)
    branch = await lock_branch(db, branch.id)
    require_writable(branch)
    user_message_id = retry_message_id
    if user_message_id is None:
        message = await append_message(db, branch, role="user", content=content, author_id=user.id)
        user_message_id = message.id
    await db.commit()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    call = ModelCall(
        route,
        LLMRequest(plan=plan, max_output_tokens=route.max_output_tokens, cache_key=str(branch.id)),
        on_text=lambda text: queue.put_nowait(sse("token", {"text": text})),
    )
    return Turn(
        turn_id=turn_id,
        user_id=user.id,
        branch=branch,
        user_message_id=user_message_id,
        call=call,
        ancestry=ancestry,
        idempotent=idempotent,
        queue=queue,
    )


async def run_turn(turn: Turn) -> None:
    try:
        await turn.call.run()
        await finalize(turn)
    except Exception:
        # The reaper releases the reservation, so credits are safe even if the database is down.
        logger.exception("could not finalize turn")
        turn.emit(
            "error", {"code": "INTERNAL", "message": "The reply could not be saved. Reload the thread."}
        )
    finally:
        registry.release(turn.branch.id)
        turn.queue.put_nowait(SENTINEL)


async def finalize(turn: Turn) -> None:
    content, aborted, error = turn.call.text, turn.call.aborted, turn.call.error
    usage, cost, meta = turn.call.outcome(turn.ancestry, turn.user_id)
    message_id = uuid7()
    # Keep a stopped reply even when it is empty: the thread should show that someone stopped it.
    keep = bool(content) or aborted
    reservation, warnings = turn.call.route.reservation, []
    async with session_scope() as db:
        if reservation:
            _, _, branch = await ledger.lock_accounts(db, reservation)
        else:
            branch = await lock_branch(db, turn.branch.id)
        if keep:
            await append_message(
                db,
                branch,
                role="assistant",
                content=content,
                meta=meta,
                message_id=message_id,
                token_count=usage.output_tokens or None,
            )
        if reservation:
            warnings = await ledger.settle(
                db, reservation, cost=cost, usage=usage, message_id=message_id if keep else None
            )
        body: dict[str, Any] = {
            "user_message_id": str(turn.user_message_id),
            "assistant_message_id": str(message_id) if keep else None,
            "content": content,
            "metadata": meta,
        }
        if error:
            body["error"] = {"code": error.code, "message": error.message}
        await turn.idempotent.complete(200, body, db)
        await db.commit()

    for name, data in outcome_events(body):
        turn.emit(name, data)
    await hub.branch_event(branch, "branch_updated", {"state": "idle"})
    await announce_warnings(branch, turn.user_id, warnings)


async def announce_warnings(branch: Branch, user_id: uuid.UUID, warnings: list[ledger.QuotaWarning]) -> None:
    for warning in warnings:
        data = {"scope": warning.scope, "percent": warning.percent}
        if warning.scope == "branch":
            await hub.branch_event(branch, "quota_warning", data)
        else:
            audience = {user_id} if warning.scope == "member" else None
            await hub.broadcast(branch.workspace_id, "quota_warning", data, audience=audience)


def outcome_events(body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    ids = {k: body[k] for k in ("user_message_id", "assistant_message_id")}
    events = [("usage", body["metadata"])]
    if "error" in body:
        events.append(("error", {**body["error"], **ids}))
    else:
        events.append(("done", {**ids, "metadata": body["metadata"]}))
    return events


async def replay(body: dict[str, Any]) -> AsyncIterator[str]:
    """The stored result of the first request: no model call, no charge, no new message."""
    if body.get("content"):
        yield sse("token", {"text": body["content"], "replayed": True})
    for name, data in outcome_events(body):
        yield sse(name, {**data, "replayed": True})


async def relay(turn: Turn, is_disconnected: Callable[[], Awaitable[bool]]) -> AsyncIterator[str]:
    """Copies events to the client, and stops the turn when the client goes away."""
    idle = 0.0
    try:
        while True:
            try:
                item = await asyncio.wait_for(turn.queue.get(), DISCONNECT_POLL_SECONDS)
            except TimeoutError:
                if await is_disconnected():
                    return
                idle += DISCONNECT_POLL_SECONDS
                if idle >= KEEPALIVE_SECONDS:
                    idle = 0.0
                    yield ": keep-alive\n\n"
                continue
            if item is SENTINEL:
                return
            idle = 0.0
            yield item
            if turn.queue.empty() and await is_disconnected():
                return
    finally:
        turn.stop.set()  # a no-op once the turn has finished


async def begin_turn(
    *, branch: Branch, user: User, content: str, retry_message_id: uuid.UUID | None, key: str
) -> Turn | dict[str, Any]:
    """Returns the started turn, or the stored body when this Idempotency-Key was already used."""
    async with session_scope() as db:
        idempotent = Idempotent(
            db,
            str(user.id),
            key,
            branch.workspace_id,
            f"branches/{branch.id}/messages",
            {"content": content, "retry": retry_message_id},
        )
        if stored := await idempotent.claim(STREAM_LEASE):
            return stored[1]
        await db.commit()
        acquired = False
        try:
            registry.acquire(branch.id)
            acquired = True
            await compact_if_needed(branch, user.id, content)
            turn = await admit(
                db,
                branch=branch,
                user=user,
                content=content,
                retry_message_id=retry_message_id,
                idempotent=idempotent,
            )
        except BaseException:
            if acquired:
                registry.release(branch.id)
            await db.rollback()
            async with session_scope() as cleanup:
                await idempotent.release(cleanup)
                await cleanup.commit()
            raise
    registry.start(turn)
    await hub.branch_event(turn.branch, "branch_updated", {"state": "streaming"})
    return turn
