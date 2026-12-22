"""Runs a request against a route: retries, circuit breaking and the free-tier fallback chain."""

import asyncio
import random
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.services.llm_router.catalog import ModelSpec
from app.services.llm_router.mock import MockLLMProvider
from app.services.llm_router.providers import (
    AnthropicProvider,
    GeminiProvider,
    LLMProvider,
    OpenAICompatibleProvider,
)
from app.services.llm_router.types import (
    Finished,
    LLMRequest,
    ProviderError,
    ProviderEvent,
    TextDelta,
    Usage,
    UsageUpdate,
)

PROVIDERS: dict[str, LLMProvider] = {
    "mock": MockLLMProvider(),
    "gemini": GeminiProvider(),
    "groq": OpenAICompatibleProvider("groq", "/openai/v1"),
    "openrouter": OpenAICompatibleProvider("openrouter", "/api/v1"),
    "openai": OpenAICompatibleProvider("openai", "/v1"),
    "anthropic": AnthropicProvider(),
}


@dataclass(frozen=True)
class Candidate:
    spec: ModelSpec
    api_key: str = field(default="", repr=False)
    # Whose quota this is: "platform", or a stored key's id. Breakers never cross that line.
    key_scope: str = "platform"
    # Which adapter runs it. Under LLM_PROVIDER=mock every model is simulated.
    adapter: str = ""

    @property
    def adapter_name(self) -> str:
        return self.adapter or self.spec.provider

    @property
    def is_byok(self) -> bool:
        return self.key_scope != "platform"


@dataclass(frozen=True)
class Selected:
    """Emitted before each attempt, so the caller knows which model is answering."""

    candidate: Candidate


RouterEvent = ProviderEvent | Selected


class CircuitBreaker:
    """Opens after 5 consecutive failures, then lets one trial request through every 30 seconds."""

    THRESHOLD = 5
    COOLDOWN = 30.0

    def __init__(self) -> None:
        self.failures = 0
        self.retry_at = 0.0

    def allow(self) -> bool:
        if self.failures < self.THRESHOLD:
            return True
        if time.monotonic() < self.retry_at:
            return False
        self.retry_at = time.monotonic() + self.COOLDOWN
        return True

    def success(self) -> None:
        self.failures = 0

    def failure(self) -> None:
        self.failures += 1
        self.retry_at = time.monotonic() + self.COOLDOWN


_breakers: dict[tuple[str, str], CircuitBreaker] = {}


def breaker_for(candidate: Candidate) -> CircuitBreaker:
    return _breakers.setdefault((candidate.adapter_name, candidate.key_scope), CircuitBreaker())


def reset_breakers() -> None:
    _breakers.clear()


_BYOK_MESSAGES = {
    "INVALID_KEY": (
        "BYOK_INVALID_KEY_401",
        "The {provider} API key was rejected. Check or replace it in the billing settings.",
    ),
    "RATE_LIMITED": (
        "BYOK_RATE_LIMIT_429",
        "Your {provider} key hit its rate limit. Wait a moment, or raise the limit in the provider console.",
    ),
    "KEY_OUT_OF_CREDIT": (
        "BYOK_OUT_OF_CREDIT",
        "Your {provider} account has no credit left. Add credit in the provider console.",
    ),
}
_PLATFORM_MESSAGES = {
    "INVALID_KEY": (
        "PLATFORM_KEY_REJECTED",
        "The demo {provider} key was rejected. Tell the workspace admin.",
    ),
    "RATE_LIMITED": (
        "FREE_TIER_BUSY",
        "The free model providers are at their limit. Try again in a minute, or add your own key.",
    ),
    "KEY_OUT_OF_CREDIT": (
        "FREE_TIER_BUSY",
        "The free {provider} quota is used up. Add your own key to continue.",
    ),
}


def user_facing(error: ProviderError, candidate: Candidate) -> ProviderError:
    table = _BYOK_MESSAGES if candidate.is_byok else _PLATFORM_MESSAGES
    code, message = table.get(error.code, (f"PROVIDER_{error.code}", error.message + "."))
    return ProviderError(
        code,
        message.format(provider=candidate.spec.provider.title()),
        status=error.status,
        retryable=error.retryable,
        retry_after=error.retry_after,
    )


def _backoff(attempt: int, error: ProviderError) -> float:
    ceiling = min(8.0, 0.5 * 2**attempt)
    delay = random.uniform(ceiling / 2, ceiling)  # noqa: S311 - jitter, not cryptography
    return max(delay, min(error.retry_after or 0.0, 10.0))


async def stream(candidates: list[Candidate], request: LLMRequest) -> AsyncIterator[RouterEvent]:
    """Yields provider events. Retries and falls back only while nothing has been shown to the user."""
    last: ProviderError | None = None
    retries = get_settings().llm_max_retries
    for index, candidate in enumerate(candidates):
        breaker = breaker_for(candidate)
        has_next = index < len(candidates) - 1
        if not breaker.allow():
            last = user_facing(ProviderError("UNAVAILABLE", "The provider is having problems"), candidate)
            continue
        for attempt in range(retries + 1):
            started = False
            try:
                yield Selected(candidate)
                provider = PROVIDERS[candidate.adapter_name]
                async with aclosing(
                    provider.stream(request, candidate.spec.name, candidate.api_key)
                ) as events:
                    async for event in events:
                        started = started or isinstance(event, TextDelta)
                        yield event
                breaker.success()
                return
            except ProviderError as error:
                if error.retryable:
                    breaker.failure()
                last = user_facing(error, candidate)
                if started:
                    raise last from error
                # A rate-limited free tier will not recover in seconds, so move on to the next one.
                if not error.retryable or attempt == retries or (error.status == 429 and has_next):
                    break
                await asyncio.sleep(_backoff(attempt, error))
    raise last or ProviderError("NO_PROVIDER", "No model provider is configured", status=503)


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage
    candidate: Candidate
    finish: str


async def complete(candidates: list[Candidate], request: LLMRequest) -> Completion:
    """Collects a whole response. For merge checks and compaction."""
    text: list[str] = []
    usage, finish, chosen = Usage(), "stop", candidates[0] if candidates else None
    async for event in stream(candidates, request):
        match event:
            case Selected(candidate=candidate):
                chosen, usage = candidate, Usage()
            case TextDelta(text=piece):
                text.append(piece)
            case UsageUpdate(usage=latest):
                usage = latest
            case Finished(reason=reason):
                finish = reason
    assert chosen is not None
    return Completion("".join(text), usage, chosen, finish)
