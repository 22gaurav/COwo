"""Models and their rate cards.

Prices are integer micro-USD per one million tokens, so USD 0.25 per 1M tokens is 250_000. For `mock` and
free-tier models they are simulated costs: nobody is billed, but quotas behave as they will in production.
Prices were checked in December 2026 and drift, so override or add entries without a code change:

MODEL_CATALOG_OVERRIDES='[{"provider":"gemini","name":"gemini-x","label":"Gemini X","context_window":1000000,
 "input":250000,"cache_read":25000,"cache_write":250000,"output":1500000}]'
"""

import json
from dataclasses import dataclass
from functools import lru_cache

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.llm_router.types import Usage

AUTO = "auto"
MILLION = 1_000_000
PLATFORM_PROVIDERS = ("gemini", "groq", "openrouter")  # free_chain, in fallback order
BYOK_PROVIDERS = ("gemini", "openai", "anthropic")  # preference order when a branch is on "auto"


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    name: str
    label: str
    context_window: int
    input: int
    cache_read: int
    cache_write: int
    output: int
    cheap: bool = False  # used for merge checks, compaction and low-credit downgrades

    def cost_micro_usd(self, usage: Usage) -> int:
        """Exact integer arithmetic, rounded up."""
        total = (
            usage.input_tokens * self.input
            + usage.cache_read_tokens * self.cache_read
            + usage.cache_write_tokens * self.cache_write
            + usage.output_tokens * self.output
        )
        return -(-total // MILLION)

    def max_cost_micro_usd(self, input_tokens: int, output_tokens: int) -> int:
        worst_input = max(self.input, self.cache_read, self.cache_write)
        return -(-(input_tokens * worst_input + output_tokens * self.output) // MILLION)


# The first model listed for a provider is its default; the first `cheap` one handles background work.
_BUILTIN = [
    ModelSpec("mock", "mock-standard", "Mock Standard", 128_000, 1_000_000, 100_000, 1_250_000, 5_000_000),
    ModelSpec("mock", "mock-lite", "Mock Lite", 128_000, 100_000, 10_000, 125_000, 500_000, cheap=True),
    ModelSpec(
        "gemini", "gemini-3.5-flash", "Gemini 3.5 Flash", 1_000_000, 1_500_000, 150_000, 1_500_000, 9_000_000
    ),
    ModelSpec(
        "gemini",
        "gemini-3.1-flash-lite",
        "Gemini 3.1 Flash-Lite",
        1_000_000,
        250_000,
        25_000,
        250_000,
        1_500_000,
        cheap=True,
    ),
    ModelSpec(
        "groq", "openai/gpt-oss-120b", "GPT-OSS 120B (Groq)", 131_072, 330_000, 165_000, 330_000, 710_000
    ),
    ModelSpec(
        "groq",
        "openai/gpt-oss-20b",
        "GPT-OSS 20B (Groq)",
        131_072,
        170_000,
        85_000,
        170_000,
        360_000,
        cheap=True,
    ),
    ModelSpec(
        "openrouter",
        "openrouter/free",
        "OpenRouter free models",
        32_000,
        100_000,
        100_000,
        100_000,
        400_000,
        cheap=True,
    ),
    ModelSpec("openai", "gpt-6.1-sol", "GPT-6.1 Sol", 1_050_000, 2_000_000, 100_000, 2_500_000, 10_000_000),
    ModelSpec("openai", "gpt-6-luna", "GPT-6 Luna", 1_050_000, 100_000, 10_000, 125_000, 500_000, cheap=True),
    ModelSpec(
        "anthropic",
        "claude-opus-5-6",
        "Claude Opus 5.6",
        1_000_000,
        4_000_000,
        200_000,
        5_000_000,
        20_000_000,
    ),
    ModelSpec(
        "anthropic",
        "claude-sonnet-5-6",
        "Claude Sonnet 5.6",
        1_000_000,
        2_000_000,
        100_000,
        2_500_000,
        10_000_000,
    ),
    ModelSpec(
        "anthropic",
        "claude-haiku-5-5",
        "Claude Haiku 5.5",
        1_000_000,
        100_000,
        10_000,
        125_000,
        500_000,
        cheap=True,
    ),
]


@lru_cache
def _catalog(overrides: str) -> dict[tuple[str, str], ModelSpec]:
    models = {(m.provider, m.name): m for m in _BUILTIN}
    for raw in json.loads(overrides) if overrides else []:
        spec = ModelSpec(**raw)
        if spec.provider == "openrouter" and not is_free_openrouter_model(spec.name):
            raise ValueError("OpenRouter runs on the platform key, so only :free models are allowed")
        models[(spec.provider, spec.name)] = spec
    return models


def is_free_openrouter_model(name: str) -> bool:
    return name == "openrouter/free" or name.endswith(":free")


def all_models() -> list[ModelSpec]:
    return list(_catalog(get_settings().model_catalog_overrides).values())


def get_model(provider: str, name: str) -> ModelSpec:
    spec = _catalog(get_settings().model_catalog_overrides).get((provider, name))
    if spec is None:
        raise AppError(422, "UNKNOWN_MODEL", f"Unknown model {provider}/{name}")
    return spec


def default_model(provider: str, *, cheap: bool = False) -> ModelSpec:
    models = [m for m in all_models() if m.provider == provider]
    return next((m for m in models if m.cheap), models[0]) if cheap else models[0]


def validate_choice(provider: str, name: str) -> None:
    if (provider == AUTO) != (name == AUTO):
        raise AppError(422, "UNKNOWN_MODEL", "Choose a provider and a model, or `auto` for both")
    if provider != AUTO:
        get_model(provider, name)
