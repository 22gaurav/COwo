"""Provider adapters. Each turns an LLMRequest into the provider's wire format and streams ProviderEvents."""

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from app.core.scrub import scrub_text
from app.services.llm_router.catalog import is_free_openrouter_model
from app.services.llm_router.http import OFFICIAL_HOSTS, get_client
from app.services.llm_router.types import (
    Finished,
    LLMRequest,
    ProviderError,
    ProviderEvent,
    TextDelta,
    Usage,
    UsageUpdate,
)

logger = logging.getLogger(__name__)
ANTHROPIC_VERSION = "2026-10-21"


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return None


def error_from_status(status: int, body: str, retry_after: float | None = None) -> ProviderError:
    """Upstream bodies are logged (scrubbed), never shown to users."""
    logger.warning("provider returned %s: %s", status, scrub_text(body[:500]))
    lowered = body.lower()
    if status in (401, 403) or "api_key_invalid" in lowered or "api key not valid" in lowered:
        return ProviderError("INVALID_KEY", "The provider rejected the API key", status=401)
    if status == 402 or "insufficient_quota" in lowered or "credit balance is too low" in lowered:
        return ProviderError("KEY_OUT_OF_CREDIT", "The provider account has no credit left", status=402)
    if status == 429:
        return ProviderError(
            "RATE_LIMITED",
            "The provider is rate limiting requests",
            status=429,
            retryable=True,
            retry_after=retry_after,
        )
    if status >= 500 or status == 408:
        return ProviderError(
            "UNAVAILABLE", "The provider is having problems", retryable=True, retry_after=retry_after
        )
    return ProviderError("BAD_REQUEST", "The provider could not process this request")


class LLMProvider(ABC):
    name: str

    @abstractmethod
    def stream(self, request: LLMRequest, model: str, api_key: str) -> AsyncIterator[ProviderEvent]:
        """An async generator. Closing it must close the upstream connection."""

    async def verify_key(self, api_key: str) -> None:
        """Raises ProviderError when the key does not work. Uses a free endpoint."""
        raise NotImplementedError


class HttpProvider(LLMProvider):
    base_path = "/v1"

    def url(self, path: str) -> str:
        return f"https://{OFFICIAL_HOSTS[self.name]}{self.base_path}{path}"

    @abstractmethod
    def headers(self, api_key: str) -> dict[str, str]: ...

    @asynccontextmanager
    async def _post(self, path: str, api_key: str, body: dict[str, Any]) -> AsyncIterator[httpx.Response]:
        try:
            async with get_client().stream(
                "POST", self.url(path), headers=self.headers(api_key), json=body
            ) as response:
                if response.status_code != 200:
                    text = (await response.aread()).decode("utf-8", "replace")
                    raise error_from_status(response.status_code, text, _retry_after(response))
                yield response
        except httpx.TimeoutException as exc:
            raise ProviderError("TIMEOUT", "The provider took too long to answer", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("UNAVAILABLE", "Could not reach the provider", retryable=True) from exc

    async def verify_key(self, api_key: str) -> None:
        try:
            response = await get_client().get(self.url("/models"), headers=self.headers(api_key))
        except httpx.HTTPError as exc:
            raise ProviderError("UNAVAILABLE", "Could not reach the provider", retryable=True) from exc
        if response.status_code != 200:
            raise error_from_status(response.status_code, response.text)


async def sse_json(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                "UNAVAILABLE", "The provider sent a malformed stream", retryable=True
            ) from exc
        if isinstance(event, dict):
            yield event


class OpenAICompatibleProvider(HttpProvider):
    """Chat Completions wire format: OpenAI, Groq and OpenRouter."""

    def __init__(self, name: str, base_path: str):
        self.name = name
        self.base_path = base_path

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    def _body(self, request: LLMRequest, model: str) -> dict[str, Any]:
        plan = request.plan
        messages = [{"role": "system", "content": plan.system_text}]
        messages += [{"role": m.role, "content": m.content} for m in (*plan.shared, *plan.volatile)]
        body: dict[str, Any] = {"model": model, "messages": messages}
        limit = "max_tokens" if self.name == "openrouter" else "max_completion_tokens"
        body[limit] = request.max_output_tokens
        if plan.tools:
            body["tools"] = [{"type": "function", "function": t} for t in plan.tools]
        if request.json_schema:
            # Groq does not stream structured outputs, so JSON tasks use one plain response.
            schema = {"name": request.task, "strict": True, "schema": request.json_schema}
            body["response_format"] = {"type": "json_schema", "json_schema": schema}
        else:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        if self.name == "openai" and request.use_cache and request.cache_key:
            body["prompt_cache_key"] = request.cache_key
        if self.name == "groq" and model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "low"  # reasoning counts against the small demo output cap
        return body

    @staticmethod
    def _usage(raw: dict[str, Any]) -> Usage:
        details = raw.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens") or 0
        written = details.get("cache_write_tokens") or 0
        prompt = raw.get("prompt_tokens") or 0
        return Usage(max(0, prompt - cached - written), cached, written, raw.get("completion_tokens") or 0)

    @staticmethod
    def _finish(reason: str) -> Finished:
        return Finished({"length": "length", "content_filter": "refusal"}.get(reason, "stop"))

    async def stream(self, request: LLMRequest, model: str, api_key: str) -> AsyncIterator[ProviderEvent]:
        if self.name == "openrouter" and not is_free_openrouter_model(model):
            raise ProviderError("BAD_REQUEST", "Only free OpenRouter models are allowed")
        body = self._body(request, model)
        async with self._post("/chat/completions", api_key, body) as response:
            if request.json_schema:
                payload = json.loads(await response.aread())
                choice = (payload.get("choices") or [{}])[0]
                yield UsageUpdate(self._usage(payload.get("usage") or {}))
                yield TextDelta((choice.get("message") or {}).get("content") or "")
                yield self._finish(choice.get("finish_reason") or "stop")
                return
            async for event in sse_json(response):
                if error := event.get("error"):
                    code = error.get("code") if isinstance(error, dict) else None
                    raise error_from_status(code if isinstance(code, int) else 502, json.dumps(error))
                for choice in event.get("choices") or []:
                    if text := (choice.get("delta") or {}).get("content"):
                        yield TextDelta(text)
                    if reason := choice.get("finish_reason"):
                        yield self._finish(reason)
                usage = event.get("usage") or (event.get("x_groq") or {}).get("usage")
                if usage:
                    yield UsageUpdate(self._usage(usage))


class AnthropicProvider(HttpProvider):
    """BYOK only: always called with a key supplied by the team, never a platform key."""

    name = "anthropic"

    def headers(self, api_key: str) -> dict[str, str]:
        return {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": "server-side-fallback-2026-07-01",
        }

    def _body(self, request: LLMRequest, model: str) -> dict[str, Any]:
        plan = request.plan
        breakpoint_ = {"cache_control": {"type": "ephemeral"}} if request.use_cache else {}

        def block(text: str, *, cached: bool = False) -> dict[str, Any]:
            return {"type": "text", "text": text, **(breakpoint_ if cached else {})}

        system = [block(plan.system, cached=not plan.workspace_context)]
        if plan.workspace_context:
            system.append(block(plan.workspace_context, cached=True))
        messages = [
            {"role": m.role, "content": [block(m.content, cached=i == len(plan.shared) - 1)]}
            for i, m in enumerate(plan.shared)
        ]
        # A last breakpoint before the new prompt lets the next turn reuse this branch's own tail.
        messages += [
            {"role": m.role, "content": [block(m.content, cached=i == len(plan.volatile) - 2)]}
            for i, m in enumerate(plan.volatile)
        ]
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": request.max_output_tokens,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        if plan.tools:
            body["tools"] = [
                {"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]}
                for t in plan.tools
            ]
        output_config: dict[str, Any] = {"effort": "low" if request.json_schema else "medium"}
        if request.json_schema:
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
        body["output_config"] = output_config
        if not model.startswith("claude-haiku"):
            # If a safety classifier declines, the API retries on its recommended fallback model.
            body["fallbacks"] = "default"
        return body

    async def stream(self, request: LLMRequest, model: str, api_key: str) -> AsyncIterator[ProviderEvent]:
        counts = {
            "input_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "output_tokens": 0,
        }
        async with self._post("/messages", api_key, self._body(request, model)) as response:
            async for event in sse_json(response):
                kind = event.get("type")
                if kind == "error":
                    error = event.get("error") or {}
                    status = {
                        "rate_limit_error": 429,
                        "authentication_error": 401,
                        "invalid_request_error": 400,
                    }
                    raise error_from_status(status.get(error.get("type"), 503), json.dumps(error))
                raw = event.get("usage") or (event.get("message") or {}).get("usage")
                if raw:
                    counts.update({k: raw[k] for k in counts if raw.get(k) is not None})
                    yield UsageUpdate(
                        Usage(
                            counts["input_tokens"],
                            counts["cache_read_input_tokens"],
                            counts["cache_creation_input_tokens"],
                            counts["output_tokens"],
                        )
                    )
                if kind == "content_block_delta" and event["delta"].get("type") == "text_delta":
                    yield TextDelta(event["delta"]["text"])
                elif kind == "message_delta":
                    reason = (event.get("delta") or {}).get("stop_reason")
                    if reason == "schema_enforcement_failed":
                        raise ProviderError(
                            "BAD_RESPONSE", "The model could not produce valid JSON", retryable=True
                        )
                    if reason:
                        yield Finished({"max_tokens": "length", "refusal": "refusal"}.get(reason, "stop"))


class GeminiProvider(HttpProvider):
    name = "gemini"
    base_path = "/v1beta"

    def headers(self, api_key: str) -> dict[str, str]:
        return {"x-goog-api-key": api_key}  # never in the URL, where proxies would log it

    def _body(self, request: LLMRequest, model: str) -> dict[str, Any]:
        plan = request.plan
        config: dict[str, Any] = {"maxOutputTokens": request.max_output_tokens}
        if model.startswith("gemini-2.5"):
            config["thinkingConfig"] = {"thinkingBudget": 0}
        elif model.startswith("gemini-"):
            # Thinking tokens count against maxOutputTokens, which is small in demo mode.
            config["thinkingConfig"] = {"thinkingLevel": "minimal" if "flash" in model else "low"}
        if request.json_schema:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = request.json_schema
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": plan.system_text}]},
            "contents": [
                {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
                for m in (*plan.shared, *plan.volatile)
            ],
            "generationConfig": config,
        }
        if plan.tools:
            body["tools"] = [{"functionDeclarations": list(plan.tools)}]
        return body

    async def stream(self, request: LLMRequest, model: str, api_key: str) -> AsyncIterator[ProviderEvent]:
        path = f"/models/{model}:streamGenerateContent?alt=sse"
        async with self._post(path, api_key, self._body(request, model)) as response:
            async for event in sse_json(response):
                if error := event.get("error"):
                    raise error_from_status(error.get("code") or 502, json.dumps(error))
                if (event.get("promptFeedback") or {}).get("blockReason"):
                    yield Finished("refusal")
                for candidate in event.get("candidates") or []:
                    for part in (candidate.get("content") or {}).get("parts") or []:
                        if part.get("text") and not part.get("thought"):
                            yield TextDelta(part["text"])
                    if reason := candidate.get("finishReason"):
                        yield Finished({"MAX_TOKENS": "length", "STOP": "stop"}.get(reason, "refusal"))
                if raw := event.get("usageMetadata"):
                    cached = raw.get("cachedContentTokenCount") or 0
                    output = (raw.get("candidatesTokenCount") or 0) + (raw.get("thoughtsTokenCount") or 0)
                    yield UsageUpdate(
                        Usage(max(0, (raw.get("promptTokenCount") or 0) - cached), cached, 0, output)
                    )
