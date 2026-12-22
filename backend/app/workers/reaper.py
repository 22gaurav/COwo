"""Periodic housekeeping inside the app process: orphaned credit holds and expired idempotency keys."""

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import delete

from app.core.config import get_settings
from app.db.session import session_scope
from app.models import IdempotencyKey
from app.services.billing.ledger import release_orphans

logger = logging.getLogger(__name__)


async def purge_idempotency_keys() -> None:
    async with session_scope() as db:
        await db.execute(delete(IdempotencyKey).where(IdempotencyKey.expires_at < datetime.now(UTC)))
        await db.commit()


JOBS = [release_orphans, purge_idempotency_keys]


async def run_reaper() -> None:
    while True:
        for job in JOBS:
            try:
                await job()
            except Exception:
                logger.exception("housekeeping job %s failed", job.__name__)
        await asyncio.sleep(get_settings().reaper_interval_seconds)
