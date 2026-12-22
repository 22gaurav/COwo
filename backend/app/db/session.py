from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_factory: async_sessionmaker[AsyncSession] | None = None


def normalize_database_url(raw: str) -> tuple[str, dict[str, Any]]:
    """Accept libpq-style URLs. asyncpg takes `ssl`, not `sslmode`, so move it to connect_args."""
    parts = urlsplit(raw)
    scheme = "postgresql+asyncpg" if parts.scheme in {"postgres", "postgresql"} else parts.scheme
    query = dict(parse_qsl(parts.query))
    connect_args: dict[str, Any] = {}
    sslmode = query.pop("sslmode", None)
    if sslmode:
        connect_args["ssl"] = sslmode
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), "")), connect_args


def get_engine() -> AsyncEngine:
    global _engine, _factory
    if _engine is None:
        settings = get_settings()
        url, connect_args = normalize_database_url(settings.database_url)
        _engine = create_async_engine(
            url,
            connect_args=connect_args,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
        )
        _factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def session_scope() -> AsyncSession:
    """`async with session_scope() as db:`; the caller commits. Uncommitted work rolls back on exit."""
    get_engine()
    assert _factory is not None
    return _factory()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with session_scope() as db:
        yield db


async def dispose_engine() -> None:
    global _engine, _factory
    if _engine is not None:
        await _engine.dispose()
    _engine = _factory = None
