import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Message, User


async def display_names(db: AsyncSession, messages: list[Message]) -> dict[uuid.UUID, str]:
    ids = {m.author_id for m in messages if m.author_id}
    if not ids:
        return {}
    rows = await db.execute(select(User.id, User.display_name).where(User.id.in_(ids)))
    return {row.id: row.display_name for row in rows}
