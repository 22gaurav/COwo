import uuid
from datetime import date
from typing import Any

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, LargeBinary, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, MicroUsd, MicroUsdZero, Timestamp, UuidPk, one_of

LEDGER_ENTRY_TYPES = ("grant", "topup", "reserve", "settle", "release", "period_reset")


class WorkspaceSubscription(Base):
    __tablename__ = "workspace_subscriptions"
    __table_args__ = (
        UniqueConstraint("workspace_id"),
        one_of("status", ("active", "past_due", "canceled")),
        # Last line of defence: the database itself refuses an overdrawn pool.
        CheckConstraint(
            "used_micro_usd >= 0 AND reserved_micro_usd >= 0 "
            "AND used_micro_usd + reserved_micro_usd <= pool_micro_usd",
            name="pool_never_negative",
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    plan_code: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    period_start: Mapped[Timestamp]
    period_end: Mapped[Timestamp]
    max_seats: Mapped[int]
    max_active_branches: Mapped[int]
    pool_micro_usd: Mapped[MicroUsd]
    used_micro_usd: Mapped[MicroUsdZero]
    reserved_micro_usd: Mapped[MicroUsdZero]
    provider_customer_id: Mapped[str | None] = mapped_column(String(255))
    provider_sub_id: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))


class CreditLedger(Base):
    """Append-only. A `reserve` row is closed by exactly one row whose key is `<reserve key>:close`."""

    __tablename__ = "credit_ledger"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        one_of("entry_type", LEDGER_ENTRY_TYPES),
        Index(None, "workspace_id", "created_at"),
        Index("ix_credit_ledger_reserves", "created_at", postgresql_where=text("entry_type = 'reserve'")),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    branch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("branches.id"))
    run_step_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("run_steps.id"))
    message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id"))
    idempotency_key: Mapped[str] = mapped_column(String(300))
    entry_type: Mapped[str] = mapped_column(String(16))
    amount_micro_usd: Mapped[MicroUsd]
    token_breakdown: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[CreatedAt]


class DemoUsageDaily(Base):
    __tablename__ = "demo_usage_daily"

    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), primary_key=True)
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True)
    turn_count: Mapped[int] = mapped_column(default=0, server_default=text("0"))


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        one_of("scope", ("workspace", "user")),
        one_of("provider", ("openai", "anthropic", "gemini")),
        CheckConstraint(
            "(scope = 'workspace' AND owner_user_id IS NULL) "
            "OR (scope = 'user' AND owner_user_id IS NOT NULL)",
            name="scope_owner_match",
        ),
        # At most one active key per provider for the workspace, and per user.
        Index(
            "uq_api_keys_active_workspace",
            "workspace_id",
            "provider",
            unique=True,
            postgresql_where=text("is_active AND scope = 'workspace'"),
        ),
        Index(
            "uq_api_keys_active_user",
            "workspace_id",
            "owner_user_id",
            "provider",
            unique=True,
            postgresql_where=text("is_active AND scope = 'user'"),
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    scope: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(32))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int]
    last4: Mapped[str] = mapped_column(String(4))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    last_verified_at: Mapped[Timestamp | None]
    created_at: Mapped[CreatedAt]
