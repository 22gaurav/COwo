"""The only outbound HTTP path to model providers, with the SSRF guard built in."""

import httpx

from app.core.config import get_settings

OFFICIAL_HOSTS = {
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "gemini": "generativelanguage.googleapis.com",
    "groq": "api.groq.com",
    "openrouter": "openrouter.ai",
}


class BlockedHostError(Exception):
    pass


def assert_official_url(url: httpx.URL | str) -> None:
    """Base URLs are never configurable. Anything but https on an official hostname is refused."""
    parsed = httpx.URL(url)
    if (
        parsed.scheme != "https"
        or parsed.host not in OFFICIAL_HOSTS.values()
        or parsed.port not in (None, 443)
        or parsed.userinfo
    ):
        raise BlockedHostError("Outbound request blocked: not an official provider host")


async def _guard(request: httpx.Request) -> None:
    assert_official_url(request.url)


_client: httpx.AsyncClient | None = None


def build_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    settings = get_settings()
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(
            settings.llm_read_timeout_seconds,
            connect=settings.llm_connect_timeout_seconds,
            pool=settings.llm_connect_timeout_seconds,
        ),
        follow_redirects=False,  # a redirect could leave the allowlist
        event_hooks={"request": [_guard]},
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = build_client()
    return _client


def set_client(client: httpx.AsyncClient | None) -> None:
    """Tests swap in a client with a fake transport."""
    global _client
    _client = client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None
