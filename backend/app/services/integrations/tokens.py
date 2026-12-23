"""One token per workspace for external tools. Integrations are off until an admin creates it."""

import hashlib
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Workspace

PREFIX = "cowo_"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # 256 random bits: no slow hash needed


def issue(workspace: Workspace) -> str:
    """Replaces any earlier token. Only its hash is kept, so it can be shown once."""
    token = PREFIX + secrets.token_urlsafe(32)
    workspace.integration_token_hash = _digest(token)
    return token


async def find_workspace(db: AsyncSession, token: str) -> Workspace | None:
    if not token.startswith(PREFIX):
        return None
    return await db.scalar(select(Workspace).where(Workspace.integration_token_hash == _digest(token)))
