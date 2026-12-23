"""Which contracts and files a merge request carries. A squash takes everything on the branch; a cherry-pick
takes only what its selected messages contain."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Branch, MergeRequest, Message
from app.services.agent_runner.work import parse_work
from app.services.contracts.ledger import branch_proposals
from app.services.contracts.validator import Proposed


async def _selected_work(db: AsyncSession, mr: MergeRequest) -> tuple[set[str], set[str]]:
    keys, files = set(), set()
    for content in await db.scalars(select(Message.content).where(Message.id.in_(mr.selected_msg_ids))):
        block = parse_work(content).block
        keys |= {c.contract_key for c in block.contracts}
        files |= {f.path for f in block.files}
    return keys, files


async def scoped_proposals(
    db: AsyncSession, mr: MergeRequest, source: Branch, summary: dict[str, Any] | None
) -> list[Proposed]:
    proposals = await branch_proposals(db, source.id)
    if mr.mode == "squash":
        return proposals
    keys, _ = await _selected_work(db, mr)
    keys |= {c["contract_key"] for c in (summary or {}).get("contracts", [])}
    return [p for p in proposals if p.contract_key in keys]


async def scoped_files(db: AsyncSession, mr: MergeRequest) -> set[str] | None:
    """None means all of them."""
    return None if mr.mode == "squash" else (await _selected_work(db, mr))[1]
