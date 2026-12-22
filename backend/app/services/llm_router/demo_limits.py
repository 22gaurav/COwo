"""Guardrails for shared free-tier keys. The daily cap lives in Postgres so a restart cannot reset it."""

import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.models import DemoUsageDaily

DAILY_MESSAGE = (
    "Daily free demo quota reached — wait until reset or paste your own free Gemini/API key in BYOK settings "
    "to continue."
)
_recent: dict[uuid.UUID, deque[float]] = defaultdict(deque)


def check_burst(user_id: uuid.UUID) -> None:
    now = time.monotonic()
    window = _recent[user_id]
    while window and now - window[0] >= 60:
        window.popleft()
    limit = get_settings().demo_user_rpm
    if len(window) >= limit:
        wait = int(60 - (now - window[0])) + 1
        raise AppError(
            429,
            "DEMO_BURST_LIMIT",
            f"Free demo mode allows {limit} messages a minute. Try again in {wait} seconds.",
            {"retry_after_seconds": wait},
        )
    window.append(now)


def reset_bursts() -> None:
    _recent.clear()


async def consume_daily_turn(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Counts one turn inside the caller's transaction, or raises 429. Safe under concurrency."""
    cap = get_settings().demo_daily_turn_cap
    now = datetime.now(UTC)
    count = None
    if cap > 0:
        count = await db.scalar(
            insert(DemoUsageDaily)
            .values(workspace_id=workspace_id, usage_date=now.date(), turn_count=1)
            .on_conflict_do_update(
                index_elements=[DemoUsageDaily.workspace_id, DemoUsageDaily.usage_date],
                set_={"turn_count": DemoUsageDaily.turn_count + 1},
                where=DemoUsageDaily.turn_count < cap,
            )
            .returning(DemoUsageDaily.turn_count)
        )
    if count is None:
        reset = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
        raise AppError(
            429, "DEMO_DAILY_CAP", DAILY_MESSAGE, {"daily_turn_cap": cap, "resets_at": reset.isoformat()}
        )
    return count
