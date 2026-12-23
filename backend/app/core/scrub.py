"""Secret scrubbing shared by logging, audit events and Sentry."""

import logging
import re
from typing import Any

REDACTED = "[REDACTED]"

_PATTERNS = [
    # sk-..., sk-ant-..., sk-or-..., sk-proj-...
    re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bant-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bgsk_[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bcowo_[A-Za-z0-9_\-]{20,}"),  # integration tokens
    re.compile(r"\bAQ\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*"),  # JWT
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}"),
]
# `key: value` / `key=value` / `'key': 'value'` inside free text such as tracebacks.
_INLINE = re.compile(
    r"(?i)([\"']?\b(?:authorization|cookie|x-admin-secret|x-api-key|x-goog-api-key|"
    r"[a-z_]*(?:api_key|secret|password))\b[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_SENSITIVE_FIELD = re.compile(
    r"(?i)(authorization|cookie|x-admin-secret|x-api-key|x-goog-api-key|api[_-]?key|token|secret|password)"
)
# Numeric usage counters contain "token" but are not secrets.
_SAFE_FIELD = re.compile(r"(?i)(_tokens|token_count|token_breakdown)$|^tokens$")


def scrub_text(text: str) -> str:
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return _INLINE.sub(lambda m: m.group(1) + REDACTED, text)


def scrub(value: Any) -> Any:
    """Recursively redact secrets from JSON-like data."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, bytes):
        return scrub_text(value.decode("utf-8", "replace"))
    if isinstance(value, dict):
        return {
            k: REDACTED
            if isinstance(k, str)
            and _SENSITIVE_FIELD.search(k)
            and not _SAFE_FIELD.search(k)
            and v is not None
            else scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, tuple | set | frozenset):
        # Header pairs such as ("authorization", "...") must be redacted as a unit.
        items = list(value)
        if len(items) == 2 and isinstance(items[0], str) and _SENSITIVE_FIELD.fullmatch(items[0]):
            return [items[0], REDACTED]
        return [scrub(v) for v in items]
    if isinstance(value, list):
        if len(value) == 2 and isinstance(value[0], str) and _SENSITIVE_FIELD.fullmatch(value[0]):
            return [value[0], REDACTED]
        return [scrub(v) for v in value]
    return value


class ScrubbingFormatter(logging.Formatter):
    """Scrubs the fully rendered record, so arguments and tracebacks are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return scrub_text(super().format(record))


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(ScrubbingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    # httpx logs full request URLs at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
