from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class Usage:
    """Token counts. `input_tokens` excludes cached tokens, whatever the provider's own convention."""

    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "usage_estimated": self.estimated,
        }


@dataclass(frozen=True)
class PromptMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class PromptPlan:
    """Four layers, frozen to volatile. Layers 1-3 must be byte-identical between turns to be cached."""

    system: str  # layer 1
    tools: tuple[dict[str, Any], ...] = ()  # layer 1, sorted by name
    workspace_context: str = ""  # layer 2: contracts, security rules, shared documents
    shared: tuple[PromptMessage, ...] = ()  # layer 3; cache breakpoint right after
    volatile: tuple[PromptMessage, ...] = ()  # layer 4; ends with the new user prompt

    @property
    def system_text(self) -> str:
        return f"{self.system}\n\n{self.workspace_context}" if self.workspace_context else self.system


@dataclass(frozen=True)
class LLMRequest:
    plan: PromptPlan
    max_output_tokens: int
    use_cache: bool = True
    cache_key: str = ""
    task: Literal["chat", "agent", "extract", "judge", "compact"] = "chat"
    json_schema: dict[str, Any] | None = None
    # Structured copy of the input, read only by MockLLMProvider so its JSON is deterministic.
    mock_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class UsageUpdate:
    usage: Usage


@dataclass(frozen=True)
class Finished:
    reason: str  # stop | length | refusal


ProviderEvent = TextDelta | UsageUpdate | Finished


class ProviderError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 502,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
