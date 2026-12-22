"""Optional Sentry. Off unless SENTRY_DSN is set, and every event is scrubbed before it leaves."""

import logging
from typing import Any

from app.core.config import Settings
from app.core.scrub import scrub

logger = logging.getLogger(__name__)


def before_send(event: dict[str, Any], _hint: dict[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        # Prompts and pasted keys travel in request bodies, so bodies are never sent at all.
        if isinstance(event.get("request"), dict):
            event["request"].pop("data", None)
            event["request"].pop("cookies", None)
        return scrub(event)
    except Exception:
        return None  # losing an event is better than leaking a secret


def init_sentry(settings: Settings) -> bool:
    dsn = settings.sentry_dsn.get_secret_value()
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed (uv sync --extra sentry)")
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.env,
        send_default_pii=False,
        include_local_variables=False,
        max_request_body_size="never",
        traces_sample_rate=0.0,
        before_send=before_send,  # type: ignore[arg-type]
        before_send_transaction=before_send,  # type: ignore[arg-type]
        before_breadcrumb=before_send,
    )
    return True
