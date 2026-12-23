import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, MicroUsd, MicroUsdZero, Timestamp, UuidPk, one_of

BILLING_MODES = ("workspace_subscription", "workspace_byok", "user_byok")
ROLES = ("owner", "admin", "editor", "viewer")
DOMAINS = ("frontend", "backend", "security", "infra", "general")


class User(Base):
    __tablename__ = "users"

    id: Mapped[UuidPk]
    external_auth_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[CreatedAt]


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (one_of("billing_mode", BILLING_MODES),)

    id: Mapped[UuidPk]
    name: Mapped[str] = mapped_column(String(200))
    # Circular FK: nullable AND deferred, so workspace + main branch can be inserted in any order
    # inside the creation transaction.
    main_branch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("branches.id", use_alter=True, deferrable=True, initially="DEFERRED")
    )
    billing_mode: Mapped[str] = mapped_column(
        String(32), default="workspace_subscription", server_default="workspace_subscription"
    )
    fallback_to_byok: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    default_provider: Mapped[str] = mapped_column(String(32), default="auto", server_default="auto")
    default_model: Mapped[str] = mapped_column(String(128), default="auto", server_default="auto")
    allow_downgrade_on_low_credits: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    allow_editor_merge_approve: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    enforce_path_ownership: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    # SHA-256 of the token external agents use. NULL: integrations are off for this workspace.
    integration_token_hash: Mapped[str | None] = mapped_column(String(64))
    # Prompt layer 2 (frozen): shared team documents / context snapshot.
    shared_context: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[CreatedAt]


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id"),
        one_of("role", ROLES),
        one_of("domain_role", DOMAINS),
        one_of("status", ("active", "removed")),
        Index(None, "user_id"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(String(16))
    domain_role: Mapped[str] = mapped_column(String(16), default="general", server_default="general")
    member_monthly_cap_micro_usd: Mapped[MicroUsd | None]
    member_period_used_micro_usd: Mapped[MicroUsdZero]
    member_period_reserved_micro_usd: Mapped[MicroUsdZero]
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (one_of("status", ("in_progress", "completed")), Index(None, "expires_at"))

    # "<actor>:<client key>", so one user can never replay another user's response.
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    endpoint: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    response_code: Mapped[int | None]
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    expires_at: Mapped[Timestamp]


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index(None, "workspace_id", "created_at", "id"),)

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[uuid.UUID | None]
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[CreatedAt]
