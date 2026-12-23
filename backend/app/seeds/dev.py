"""Local demo data: four users and one shared workspace. Runs only with the dev auth bypass."""

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.models import User, WorkspaceMember
from app.services.workspaces import add_member, create_workspace

DEV_USERS = [
    ("alice@demo.local", "Alice", "owner", "frontend"),
    ("bob@demo.local", "Bob", "editor", "backend"),
    ("priya@demo.local", "Priya", "admin", "security"),
    ("sam@demo.local", "Sam", "viewer", "general"),
]


async def seed_dev_data(db: AsyncSession) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(727001)"))
    for email, name, *_ in DEV_USERS:
        await db.execute(
            insert(User).values(id=uuid7(), email=email, display_name=name).on_conflict_do_nothing()
        )
    alice = (await db.execute(select(User).where(User.email == DEV_USERS[0][0]))).scalar_one()
    already = await db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.user_id == alice.id).limit(1))
    if already is None:
        workspace = await create_workspace(db, alice, "Demo workspace", DEV_USERS[0][3])
        for email, name, role, domain in DEV_USERS[1:]:
            await add_member(db, workspace.id, email, name, role, domain)
    await db.commit()
