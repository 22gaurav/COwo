"""BillingAndKeyResolver: runs before every model call. Phase 2 has platform routes only."""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.models import Workspace
from app.services.llm_router.catalog import AUTO, PLATFORM_PROVIDERS, default_model, get_model
from app.services.llm_router.router import Candidate


@dataclass(frozen=True)
class Route:
    candidates: list[Candidate]
    billing_mode: str
    max_output_tokens: int
    is_demo_free_tier: bool = False
    downgraded: bool = False


def platform_route(provider: str, model: str, *, cheap: bool = False, downgraded: bool = False) -> Route:
    """Platform inference: the $0 mock, or the free-tier chain with the platform's own free keys."""
    settings = get_settings()
    limit = settings.platform_max_output_tokens
    if settings.llm_provider == "mock":
        spec = default_model("mock", cheap=cheap) if provider == AUTO or cheap else get_model(provider, model)
        return Route(
            [Candidate(spec, adapter="mock")], "workspace_subscription", limit, downgraded=downgraded
        )

    if provider != AUTO and provider not in PLATFORM_PROVIDERS:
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
    order = ["groq", "gemini", "openrouter"] if cheap else list(PLATFORM_PROVIDERS)
    if provider != AUTO and not cheap:
        order.sort(key=lambda p: p != provider)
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


async def resolve_route(
    db: AsyncSession,
    workspace: Workspace,
    actor_id: uuid.UUID,
    provider: str,
    model: str,
    *,
    cheap: bool = False,
) -> Route:
    return platform_route(provider, model, cheap=cheap)
