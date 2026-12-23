"""Atomic credit reservation and settlement.

Every function here runs inside the caller's transaction and locks rows in one order: subscription, member,
branch. That order is what keeps concurrent turns free of deadlocks.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.ids import uuid7
from app.db.session import session_scope
from app.models import Branch, CreditLedger, WorkspaceMember, WorkspaceSubscription
from app.services.billing.provider import get_billing_provider, lock_subscription
from app.services.dag.branches import lock_branch
from app.services.llm_router.types import Usage

logger = logging.getLogger(__name__)
WARN_AT = 0.8


class PoolExhausted(AppError):
    def __init__(self) -> None:
        super().__init__(
            402,
            "POOL_EXHAUSTED",
            "The team's credit pool cannot cover the next message or step. Ask an admin to top it up, or use "
            "your own API key. Nothing in this thread was lost.",
        )


@dataclass(frozen=True)
class Reservation:
    key: str
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    branch_id: uuid.UUID
    amount: int
    run_step_id: uuid.UUID | None = None


@dataclass(frozen=True)
class QuotaWarning:
    scope: str  # pool | member | branch
    percent: int


async def _lock_member(db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> WorkspaceMember:
    return (
        await db.scalars(
            select(WorkspaceMember)
            .where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


async def reserve(
    db: AsyncSession,
    *,
    key: str,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    branch_id: uuid.UUID,
    est_max: int,
    run_step_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> Reservation:
    """Hold the worst-case cost before calling the model. Raises 402 if it does not fit."""
    sub = await lock_subscription(db, workspace_id)
    if sub.status != "active":
        raise AppError(402, "SUBSCRIPTION_INACTIVE", "The team subscription is not active")
    if await get_billing_provider().roll_period_if_due(db, sub):
        await db.flush()

    reserved = await db.scalar(
        update(WorkspaceSubscription)
        .where(
            WorkspaceSubscription.workspace_id == workspace_id,
            WorkspaceSubscription.pool_micro_usd
            - WorkspaceSubscription.used_micro_usd
            - WorkspaceSubscription.reserved_micro_usd
            >= est_max,
        )
        .values(reserved_micro_usd=WorkspaceSubscription.reserved_micro_usd + est_max)
        .returning(WorkspaceSubscription.id)
        .execution_options(synchronize_session=False)
    )
    if reserved is None:
        raise PoolExhausted

    # Usage is tracked whether or not a cap is set, so a cap added later starts from the true number.
    member = await _lock_member(db, workspace_id, user_id)
    cap = member.member_monthly_cap_micro_usd
    committed = member.member_period_used_micro_usd + member.member_period_reserved_micro_usd
    if cap is not None and committed + est_max > cap:
        raise AppError(
            402,
            "MEMBER_CAP_REACHED",
            "The next message or step would exceed your monthly budget. Ask an admin to raise it.",
        )
    member.member_period_reserved_micro_usd += est_max

    branch = await lock_branch(db, branch_id)
    cap = branch.branch_cap_micro_usd
    if cap is not None and branch.branch_used_micro_usd + branch.branch_reserved_micro_usd + est_max > cap:
        raise AppError(
            402,
            "BRANCH_CAP_REACHED",
            "The next message or step would exceed this thread's budget. Ask an admin to raise it.",
        )
    branch.branch_reserved_micro_usd += est_max

    db.add(
        CreditLedger(
            workspace_id=workspace_id,
            user_id=user_id,
            branch_id=branch_id,
            run_step_id=run_step_id,
            idempotency_key=key,
            entry_type="reserve",
            amount_micro_usd=est_max,
            token_breakdown=detail or {},
        )
    )
    await db.flush()
    return Reservation(key, workspace_id, user_id, branch_id, est_max, run_step_id)


async def lock_accounts(
    db: AsyncSession, reservation: Reservation
) -> tuple[WorkspaceSubscription, WorkspaceMember, Branch]:
    sub = await lock_subscription(db, reservation.workspace_id)
    member = await _lock_member(db, reservation.workspace_id, reservation.user_id)
    branch = await lock_branch(db, reservation.branch_id)
    return sub, member, branch


async def _close(
    db: AsyncSession,
    reservation: Reservation,
    entry_type: str,
    amount: int,
    detail: dict[str, Any],
    message_id: uuid.UUID | None = None,
) -> bool:
    """The unique `<key>:close` row decides who closes a reservation: the settlement or the reaper."""
    inserted = await db.scalar(
        insert(CreditLedger)
        .values(
            id=uuid7(),
            workspace_id=reservation.workspace_id,
            user_id=reservation.user_id,
            branch_id=reservation.branch_id,
            run_step_id=reservation.run_step_id,
            message_id=message_id,
            idempotency_key=f"{reservation.key}:close",
            entry_type=entry_type,
            amount_micro_usd=amount,
            token_breakdown=detail,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(CreditLedger.id)
    )
    return inserted is not None


def _crossed(before: int, after: int, limit: int | None) -> int | None:
    """The percentage, only on the turn that crosses the warning line."""
    if not limit or not before < limit * WARN_AT <= after:
        return None
    return min(100, after * 100 // limit)


async def settle(
    db: AsyncSession, reservation: Reservation, *, cost: int, usage: Usage, message_id: uuid.UUID | None
) -> list[QuotaWarning]:
    """Release the hold and charge what was really used."""
    sub, member, branch = await lock_accounts(db, reservation)
    # A reply can cost more than its estimate. It is charged in full unless that would eat into the pool
    # beyond what is free, so the pool can never go negative.
    free = sub.pool_micro_usd - sub.used_micro_usd - (sub.reserved_micro_usd - reservation.amount)
    charged = min(cost, max(0, free))
    detail = {**usage.as_dict(), "reserve_key": reservation.key, "reserved_micro_usd": reservation.amount}
    if charged < cost:
        detail["uncharged_micro_usd"] = cost - charged
    if not await _close(db, reservation, "settle", charged, detail, message_id):
        logger.error("reservation %s was already closed", reservation.key)
        return []

    before = (sub.used_micro_usd, member.member_period_used_micro_usd, branch.branch_used_micro_usd)
    sub.reserved_micro_usd -= reservation.amount
    sub.used_micro_usd += charged
    member.member_period_reserved_micro_usd -= reservation.amount
    member.member_period_used_micro_usd += charged
    branch.branch_reserved_micro_usd -= reservation.amount
    branch.branch_used_micro_usd += charged
    await db.flush()
    checks = [
        ("pool", before[0], sub.used_micro_usd, sub.pool_micro_usd),
        ("member", before[1], member.member_period_used_micro_usd, member.member_monthly_cap_micro_usd),
        ("branch", before[2], branch.branch_used_micro_usd, branch.branch_cap_micro_usd),
    ]
    return [QuotaWarning(s, p) for s, b, a, limit in checks if (p := _crossed(b, a, limit)) is not None]


async def release_orphans() -> int:
    """Crash recovery: release holds that nobody settled within the reservation TTL."""
    cutoff = datetime.now(UTC) - timedelta(seconds=get_settings().reservation_ttl_seconds)
    closing = aliased(CreditLedger)
    async with session_scope() as db:
        rows = (
            await db.scalars(
                select(CreditLedger)
                .join(WorkspaceSubscription, WorkspaceSubscription.workspace_id == CreditLedger.workspace_id)
                .where(
                    CreditLedger.entry_type == "reserve",
                    CreditLedger.created_at < cutoff,
                    WorkspaceSubscription.reserved_micro_usd > 0,
                    ~exists(
                        select(literal(1)).where(
                            closing.idempotency_key == CreditLedger.idempotency_key + ":close"
                        )
                    ),
                )
                .order_by(CreditLedger.created_at)
                .limit(500)
            )
        ).all()
    released = 0
    for row in rows:
        released += await _release(row, "orphaned")
    if released:
        logger.warning("released %d orphaned credit reservations", released)
    return released


async def _release(row: CreditLedger, reason: str) -> bool:
    """Gives a hold back in full. False when it was already settled or released."""
    if row.user_id is None or row.branch_id is None:
        return False
    held = Reservation(
        row.idempotency_key,
        row.workspace_id,
        row.user_id,
        row.branch_id,
        row.amount_micro_usd,
        row.run_step_id,
    )
    async with session_scope() as db:
        sub, member, branch = await lock_accounts(db, held)
        closed = await _close(db, held, "release", held.amount, {"reason": reason, "reserve_key": held.key})
        if closed:
            sub.reserved_micro_usd -= held.amount
            member.member_period_reserved_micro_usd -= held.amount
            branch.branch_reserved_micro_usd -= held.amount
        await db.commit()
    return closed


async def release_key(key: str, *, reason: str) -> bool:
    """Releases one hold right away, when it is certain that nobody will settle it."""
    async with session_scope() as db:
        row = await db.scalar(
            select(CreditLedger).where(
                CreditLedger.idempotency_key == key, CreditLedger.entry_type == "reserve"
            )
        )
    return row is not None and await _release(row, reason)
