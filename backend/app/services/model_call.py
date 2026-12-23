"""One streamed model call that someone may interrupt. Chat turns and agent steps both run on this."""

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.config import get_settings
from app.models import Message
from app.services.billing.resolver import Route
from app.services.llm_router import router
from app.services.llm_router.prompt import plan_tokens
from app.services.llm_router.tokens import estimate_tokens
from app.services.llm_router.types import (
    Finished,
    LLMRequest,
    ProviderError,
    TextDelta,
    Usage,
    UsageUpdate,
)

logger = logging.getLogger(__name__)


def cache_cold_reason(ancestry: list[Message], provider: str, model: str) -> str | None:
    """A provider's prompt cache is per model, so switching mid-branch starts it cold."""
    previous = next((m for m in reversed(ancestry) if m.role == "assistant" and m.meta.get("model")), None)
    if previous is None:
        return None
    return (
        "model_switched" if (previous.meta["provider"], previous.meta["model"]) != (provider, model) else None
    )


@dataclass
class ModelCall:
    route: Route
    request: LLMRequest
    on_text: Callable[[str], None]
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    parts: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    candidate: router.Candidate | None = None
    finish: str = "stop"
    aborted: bool = False
    error: ProviderError | None = None

    @property
    def text(self) -> str:
        return "".join(self.parts)

    async def _consume(self) -> None:
        async for event in router.stream(self.route.candidates, self.request):
            match event:
                case router.Selected(candidate=candidate):
                    self.candidate, self.usage = candidate, Usage()
                case TextDelta(text=text):
                    self.parts.append(text)
                    self.on_text(text)
                case UsageUpdate(usage=usage):
                    self.usage = usage
                case Finished(reason=reason):
                    self.finish = reason

    async def run(self) -> None:
        """Returns when the call has ended, was stopped, or failed. Never raises for a provider error."""
        work = asyncio.create_task(self._consume())
        stopper = asyncio.create_task(self.stop.wait())
        try:
            await asyncio.wait(
                {work, stopper},
                timeout=get_settings().stream_max_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not work.done():
                self.aborted = self.stop.is_set()
                if not self.aborted:
                    self.error = ProviderError(
                        "REPLY_TIMEOUT", "The reply took too long and was cut off", status=504
                    )
                work.cancel()  # raises inside the httpx stream, which closes the upstream connection
            result = (await asyncio.gather(work, return_exceptions=True))[0]
        finally:
            stopper.cancel()
        if isinstance(result, ProviderError):
            self.error = result
        elif isinstance(result, Exception):
            logger.error("model call failed", exc_info=result)
            self.error = ProviderError(
                "INTERNAL", "Something went wrong while generating the reply", status=500
            )
        if not self.aborted and self.error is None and not self.text.strip():
            self.error = (
                ProviderError("REPLY_REFUSED", "The model declined to answer this message", status=422)
                if self.finish == "refusal"
                else ProviderError("EMPTY_REPLY", "The model returned an empty reply. Try again.")
            )

    def measured_usage(self) -> Usage:
        """Reported usage. Providers send final counts at the end, so an interrupted reply is estimated."""
        text, usage = self.text, self.usage
        interrupted = self.aborted or self.error is not None
        if not text and not interrupted:
            return usage
        seen_input = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
        if not text and not seen_input:
            return usage
        output_floor = estimate_tokens(text) if text else 0
        if seen_input and (usage.output_tokens >= output_floor or not interrupted) and usage.output_tokens:
            return usage
        return Usage(
            usage.input_tokens if seen_input else plan_tokens(self.request.plan),
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            max(usage.output_tokens, output_floor),
            estimated=True,
        )

    def outcome(self, ancestry: list[Message], payer_id: uuid.UUID) -> tuple[Usage, int, dict[str, Any]]:
        """(usage, cost, message metadata) once `run` has returned."""
        usage = self.measured_usage()
        candidate = self.candidate or self.route.candidates[0]
        cost = candidate.spec.cost_micro_usd(usage)
        meta: dict[str, Any] = {
            "provider": candidate.spec.provider,
            "model": candidate.spec.name,
            **usage.as_dict(),
            "cost_micro_usd": cost,
            "billing_mode_used": self.route.billing_mode,
            "is_demo_free_tier": self.route.is_demo_free_tier,
            "requested_by": str(payer_id),
            "aborted": self.aborted,
            "finish_reason": "error" if self.error else self.finish,
        }
        if candidate.adapter == "mock":
            meta["simulated"] = True
        if self.route.downgraded:
            meta["downgraded"] = True
        if reason := cache_cold_reason(ancestry, candidate.spec.provider, candidate.spec.name):
            meta["cache_cold_reason"] = reason
        return usage, cost, meta
