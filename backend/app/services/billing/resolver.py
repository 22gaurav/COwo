"""BillingAndKeyResolver: decides who pays for a model call, and with which key, before every call.

1. workspace_subscription: the team pool. Platform inference (mock or free tier), credits reserved up front.
2. workspace_byok: the team's shared developer API key. No credits; spend is only estimated.
3. user_byok: the caller's own developer API key.

Consumer plans (ChatGPT Plus, Claude Pro, Gemini app) are not supported in any form.
"""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.vault import unseal
from app.models import ApiKey, Workspace, WorkspaceSubscription
from app.services.billing import ledger
from app.services.billing.ledger import PoolExhausted, Reservation
from app.services.llm_router.catalog import AUTO, BYOK_PROVIDERS, PLATFORM_PROVIDERS, default_model, get_model
from app.services.llm_router.router import Candidate

LOW_POOL_FRACTION = 0.15


@dataclass(frozen=True)
class Route:
    candidates: list[Candidate] = field(repr=False)
    billing_mode: str
    max_output_tokens: int
    is_demo_free_tier: bool = False
    downgraded: bool = False
    reservation: Reservation | None = None


def platform_route(provider: str, model: str, *, cheap: bool = False, downgraded: bool = False) -> Route:
    """Platform inference: the $0 mock, or the free-tier chain with the platform's own free keys."""
    settings = get_settings()
    limit = settings.platform_max_output_tokens
    if settings.llm_provider == "mock":
        spec = default_model("mock", cheap=cheap) if provider == AUTO or cheap else get_model(provider, model)
        return Route(
            [Candidate(spec, adapter="mock")], "workspace_subscription", limit, downgraded=downgraded
        )

    if provider not in (AUTO, "mock", *PLATFORM_PROVIDERS):
        raise AppError(
            409,
            "MODEL_NEEDS_OWN_KEY",
            "The team pool runs on free models. Pick a free model, or switch billing to your own API key.",
        )
    keys = {
        "gemini": settings.gemini_api_key.get_secret_value(),
        "groq": settings.groq_api_key.get_secret_value(),
        "openrouter": settings.openrouter_api_key.get_secret_value(),
    }
    # Groq is quickest at short JSON answers, so background checks try it first.
    order = (
        ["groq", "gemini", "openrouter"] if cheap else sorted(PLATFORM_PROVIDERS, key=lambda p: p != provider)
    )
    candidates = []
    for name in order:
        if keys[name]:
            chosen = provider == name and not cheap
            spec = get_model(name, model) if chosen else default_model(name, cheap=cheap)
            candidates.append(Candidate(spec, keys[name]))
    if not candidates:
        raise AppError(503, "NO_FREE_PROVIDER", "No free model key is configured on this server")
    return Route(
        candidates,
        "workspace_subscription",
        limit,
        is_demo_free_tier=settings.demo_free_mode,
        downgraded=downgraded,
    )


async def _active_keys(
    db: AsyncSession, workspace_id: uuid.UUID, owner_id: uuid.UUID | None
) -> dict[str, ApiKey]:
    owner = ApiKey.owner_user_id.is_(None) if owner_id is None else ApiKey.owner_user_id == owner_id
    rows = await db.scalars(
        select(ApiKey).where(ApiKey.workspace_id == workspace_id, ApiKey.is_active, owner)
    )
    return {row.provider: row for row in rows}


async def byok_route(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    mode: str,
    user_id: uuid.UUID,
    provider: str,
    model: str,
    *,
    cheap: bool,
) -> Route:
    keys = await _active_keys(db, workspace_id, user_id if mode == "user_byok" else None)
    if provider not in BYOK_PROVIDERS:  # "auto", or a platform-only model left over from another billing mode
        provider = next((p for p in BYOK_PROVIDERS if p in keys), AUTO)
        model = AUTO
    row = keys.get(provider)
    if row is None:
        wanted = "" if provider == AUTO else f" for {provider.title()}"
        message = (
            f"You have no API key{wanted} in this workspace. Add your own key, or ask an admin to change how "
            "the team pays."
            if mode == "user_byok"
            else f"The team has no shared API key{wanted}. Ask an admin to add one."
        )
        raise AppError(409, "BYOK_KEY_MISSING", message, {"provider": provider, "scope": mode})
    spec = default_model(provider, cheap=cheap) if cheap or model == AUTO else get_model(provider, model)
    candidate = Candidate(spec, await unseal(db, row), key_scope=str(row.id))
    return Route([candidate], mode, get_settings().byok_max_output_tokens)


async def _pool_is_low(db: AsyncSession, workspace_id: uuid.UUID) -> bool:
    sub = await db.scalar(
        select(WorkspaceSubscription).where(WorkspaceSubscription.workspace_id == workspace_id)
    )
    if sub is None:
        return False
    return (
        sub.pool_micro_usd - sub.used_micro_usd - sub.reserved_micro_usd
        < sub.pool_micro_usd * LOW_POOL_FRACTION
    )


async def authorize(
    db: AsyncSession,
    workspace: Workspace,
    *,
    key: str,
    user_id: uuid.UUID,
    branch_id: uuid.UUID,
    provider: str,
    model: str,
    input_tokens: int,
    cheap: bool = False,
    max_output_tokens: int | None = None,
    run_step_id: uuid.UUID | None = None,
) -> Route:
    """Pick the route and, for the team pool, reserve its worst-case cost in the caller's transaction."""
    mode = workspace.billing_mode
    if mode != "workspace_subscription":
        return await byok_route(db, workspace.id, mode, user_id, provider, model, cheap=cheap)

    # Only turns with no explicitly chosen model are downgraded: a deliberate choice is respected.
    downgrade = (
        workspace.allow_downgrade_on_low_credits and provider == AUTO and await _pool_is_low(db, workspace.id)
    )
    route = platform_route(provider, model, cheap=cheap or downgrade, downgraded=downgrade)
    output = max_output_tokens or route.max_output_tokens
    est_max = max(c.spec.max_cost_micro_usd(input_tokens, output) for c in route.candidates)
    try:
        async with db.begin_nested():
            reservation = await ledger.reserve(
                db,
                key=key,
                workspace_id=workspace.id,
                user_id=user_id,
                branch_id=branch_id,
                run_step_id=run_step_id,
                est_max=est_max,
                detail={"estimated_input_tokens": input_tokens, "max_output_tokens": output},
            )
    except PoolExhausted:
        if not workspace.fallback_to_byok:
            raise
        try:
            return await byok_route(db, workspace.id, "workspace_byok", user_id, AUTO, AUTO, cheap=cheap)
        except AppError:
            raise PoolExhausted from None
    return Route(route.candidates, mode, output, route.is_demo_free_tier, route.downgraded, reservation)
