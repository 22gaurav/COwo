"""Billed model calls that are not chat turns: merge checks and compaction."""

import asyncio
import uuid

from app.core.config import get_settings
from app.core.ids import uuid7
from app.core.rbac import get_workspace
from app.db.session import session_scope
from app.services.billing import ledger
from app.services.billing.resolver import authorize
from app.services.llm_router import demo_limits, router
from app.services.llm_router.catalog import AUTO, BYOK_PROVIDERS
from app.services.llm_router.prompt import plan_tokens
from app.services.llm_router.types import LLMRequest, ProviderError, Usage


async def billed_completion(
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    branch_id: uuid.UUID,
    provider: str,
    request: LLMRequest,
    counts_as_turn: bool,
) -> router.Completion:
    """Runs on a cheap model, paid for exactly like a chat turn: reserve, call, settle."""
    async with session_scope() as db:
        route = await authorize(
            db,
            await get_workspace(db, workspace_id),
            key=f"{request.task}:{uuid7()}",
            user_id=user_id,
            branch_id=branch_id,
            provider=provider if provider in BYOK_PROVIDERS else AUTO,
            model=AUTO,
            input_tokens=plan_tokens(request.plan),
            cheap=True,
            max_output_tokens=request.max_output_tokens,
        )
        if route.is_demo_free_tier and counts_as_turn:
            await demo_limits.consume_daily_turn(db, workspace_id)
        await db.commit()

    completion = None
    try:
        async with asyncio.timeout(get_settings().stream_max_seconds):
            completion = await router.complete(route.candidates, request)
        return completion
    except TimeoutError as exc:
        raise ProviderError("TIMEOUT", "The model took too long to answer") from exc
    finally:
        if route.reservation:
            usage = completion.usage if completion else Usage()
            cost = completion.candidate.spec.cost_micro_usd(usage) if completion else 0
            async with session_scope() as db:
                await ledger.settle(db, route.reservation, cost=cost, usage=usage, message_id=None)
                await db.commit()
