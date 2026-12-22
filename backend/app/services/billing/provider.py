"""BillingProvider: the seam where a real payment processor plugs in later.

Only MockAdminBillingAdapter is active. A Stripe/Razorpay/Dodo adapter would create the external customer
and subscription, store their ids in `provider_customer_id` / `provider_sub_id`, and call the same methods
from its webhook handler. Nothing else in the application changes.
"""

import uuid
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, not_found
from app.models import CreditLedger, WorkspaceMember, WorkspaceSubscription

PERIOD = timedelta(days=30)


async def lock_subscription(db: AsyncSession, workspace_id: uuid.UUID) -> WorkspaceSubscription:
    """Lock order everywhere: subscription, then member, then branch."""
    sub = await db.scalar(
        select(WorkspaceSubscription)
        .where(WorkspaceSubscription.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if sub is None:
        raise not_found("Workspace subscription")
    return sub


class BillingProvider(ABC):
    @abstractmethod
    async def create_subscription(
        self, db: AsyncSession, workspace_id: uuid.UUID, actor_id: uuid.UUID
    ) -> WorkspaceSubscription: ...

    @abstractmethod
    async def add_credits(
        self,
        db: AsyncSession,
        workspace_id: uuid.UUID,
        amount_micro_usd: int,
        *,
        kind: str,
        idempotency_key: str,
        note: str = "",
    ) -> WorkspaceSubscription:
        """kind: `grant` and `topup` add to the pool; `reset` starts a new period with exactly this pool."""

    async def roll_period_if_due(self, db: AsyncSession, sub: WorkspaceSubscription) -> bool:
        """Start a new billing period. The caller holds the subscription lock."""
        now = datetime.now(UTC)
        if now < sub.period_end:
            return False
        periods = (now - sub.period_end) // PERIOD + 1
        await self._reset_period(db, sub, start=sub.period_end + PERIOD * (periods - 1))
        return True

    async def _reset_period(self, db: AsyncSession, sub: WorkspaceSubscription, *, start: datetime) -> None:
        used_before = sub.used_micro_usd
        sub.period_start, sub.period_end = start, start + PERIOD
        sub.used_micro_usd = 0
        sub.version += 1
        await db.execute(
            update(WorkspaceMember)
            .where(WorkspaceMember.workspace_id == sub.workspace_id)
            .values(member_period_used_micro_usd=0)
        )
        db.add(
            CreditLedger(
                workspace_id=sub.workspace_id,
                idempotency_key=f"period:{sub.workspace_id}:{sub.version}",
                entry_type="period_reset",
                amount_micro_usd=used_before,
                token_breakdown={"period_start": start.isoformat()},
            )
        )


class MockAdminBillingAdapter(BillingProvider):
    """₹0 mode: subscriptions exist only in Postgres, credits come from the admin endpoint."""

    async def create_subscription(
        self, db: AsyncSession, workspace_id: uuid.UUID, actor_id: uuid.UUID
    ) -> WorkspaceSubscription:
        settings = get_settings()
        now = datetime.now(UTC)
        sub = WorkspaceSubscription(
            workspace_id=workspace_id,
            plan_code="demo_team",
            status="active",
            period_start=now,
            period_end=now + PERIOD,
            max_seats=settings.seed_max_seats,
            max_active_branches=settings.seed_max_active_branches,
            pool_micro_usd=settings.seed_pool_micro_usd,
        )
        db.add(sub)
        db.add(
            CreditLedger(
                workspace_id=workspace_id,
                user_id=actor_id,
                idempotency_key=f"seed:{workspace_id}",
                entry_type="grant",
                amount_micro_usd=settings.seed_pool_micro_usd,
                token_breakdown={"note": "initial demo pool"},
            )
        )
        return sub

    async def add_credits(
        self,
        db: AsyncSession,
        workspace_id: uuid.UUID,
        amount_micro_usd: int,
        *,
        kind: str,
        idempotency_key: str,
        note: str = "",
    ) -> WorkspaceSubscription:
        sub = await lock_subscription(db, workspace_id)
        await self.roll_period_if_due(db, sub)
        if kind == "reset":
            if amount_micro_usd < sub.reserved_micro_usd:
                raise AppError(
                    409,
                    "RESERVATIONS_IN_FLIGHT",
                    "Replies in progress have reserved more than the new pool. Try again in a minute.",
                )
            await self._reset_period(db, sub, start=datetime.now(UTC))
            sub.pool_micro_usd = amount_micro_usd
        else:
            sub.pool_micro_usd += amount_micro_usd
            sub.version += 1
        db.add(
            CreditLedger(
                workspace_id=workspace_id,
                idempotency_key=f"credit:{workspace_id}:{idempotency_key}",
                entry_type="topup" if kind == "topup" else "grant",
                amount_micro_usd=amount_micro_usd,
                token_breakdown={"kind": kind, "note": note},
            )
        )
        await db.flush()
        return sub


def get_billing_provider() -> BillingProvider:
    adapters: dict[str, type[BillingProvider]] = {"mock_admin": MockAdminBillingAdapter}
    return adapters[get_settings().billing_adapter]()
