"""Authentication: local dev bypass, or Clerk session JWTs verified against the JWKS."""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.ids import uuid7
from app.db.session import get_db
from app.models import User

logger = logging.getLogger(__name__)
DEV_USER_HEADER = "X-Dev-User"


@dataclass(frozen=True)
class Identity:
    user: User
    expires_at: float | None = None  # epoch seconds; None for dev auth


def unauthorized(message: str = "Authentication required") -> AppError:
    return AppError(401, "UNAUTHENTICATED", message)


class JwksCache:
    """Fetches Clerk's signing keys, refreshing hourly or (rate limited) on an unknown key id."""

    def __init__(self) -> None:
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, url: str, kid: str) -> Any:
        async with self._lock:
            age = time.monotonic() - self._fetched_at
            if not self._keys or age > 3600 or (kid not in self._keys and age > 30):
                async with httpx.AsyncClient(timeout=5) as client:
                    response = await client.get(url)
                    response.raise_for_status()
                self._keys = {k.key_id: k.key for k in jwt.PyJWKSet.from_dict(response.json()).keys}
                self._fetched_at = time.monotonic()
        if kid not in self._keys:
            raise unauthorized("Unknown signing key")
        return self._keys[kid]


jwks_cache = JwksCache()


async def verify_clerk_token(token: str, settings: Settings) -> dict[str, Any]:
    try:
        kid = jwt.get_unverified_header(token).get("kid", "")
        key = await jwks_cache.get(settings.clerk_jwks_url, kid)
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=settings.clerk_issuer.rstrip("/"),
            leeway=10,
            options={"require": ["exp", "iat", "sub", "iss"], "verify_aud": False},
        )
    except jwt.PyJWTError as exc:
        raise unauthorized("Invalid or expired session token") from exc
    except httpx.HTTPError as exc:
        logger.warning("JWKS fetch failed: %s", type(exc).__name__)
        raise AppError(503, "AUTH_UNAVAILABLE", "Sign-in service is unreachable, try again") from exc
    azp = claims.get("azp")
    if azp and azp.rstrip("/") not in settings.cors_origins:
        raise unauthorized("Token was issued for a different application")
    return claims


async def _user_for_claims(db: AsyncSession, claims: dict[str, Any]) -> User:
    sub = claims["sub"]
    user = await db.scalar(select(User).where(User.external_auth_id == sub))
    if user:
        return user
    email = str(claims.get("email") or "").strip().lower()
    verified = claims.get("email_verified") is True
    if email and verified:
        # An invite created this row before the person ever signed in: claim it.
        invited = await db.scalar(select(User).where(User.email == email).with_for_update())
        if invited:
            if invited.external_auth_id not in (None, sub):
                raise unauthorized("This email belongs to a different account")
            invited.external_auth_id = sub
            invited.display_name = claims.get("name") or invited.display_name
            await db.commit()
            return invited
    # Without a verified email, never touch or reveal an existing row for that address.
    stored_email = email if email and verified else f"{sub}@users.invalid"
    await db.execute(
        insert(User)
        .values(
            id=uuid7(),
            external_auth_id=sub,
            email=stored_email,
            display_name=claims.get("name") or stored_email.split("@")[0],
        )
        .on_conflict_do_nothing()
    )
    await db.commit()
    user = await db.scalar(select(User).where(User.external_auth_id == sub))
    if user is None:
        raise unauthorized("Could not create your account")
    return user


async def authenticate(
    db: AsyncSession, *, dev_user: str | None, bearer: str | None, settings: Settings | None = None
) -> Identity:
    settings = settings or get_settings()
    if settings.dev_auth_bypass and settings.env == "local":
        if not dev_user:
            raise unauthorized(f"Send the {DEV_USER_HEADER} header (for example alice@demo.local)")
        user = await db.scalar(select(User).where(User.email == dev_user.strip().lower()))
        if user is None:
            raise unauthorized("Unknown dev user")
        return Identity(user)
    if settings.clerk_enabled:
        if not bearer:
            raise unauthorized()
        claims = await verify_clerk_token(bearer, settings)
        return Identity(await _user_for_claims(db, claims), float(claims["exp"]))
    raise unauthorized("No authentication method is enabled on this server")


def bearer_token(header: str | None) -> str | None:
    scheme, _, token = (header or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token else None


async def current_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    identity = await authenticate(
        db,
        dev_user=request.headers.get(DEV_USER_HEADER),
        bearer=bearer_token(request.headers.get("Authorization")),
    )
    return identity.user
