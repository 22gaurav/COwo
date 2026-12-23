import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, MicroUsd, MicroUsdZero, Timestamp, UuidPk, one_of
from app.models.core import DOMAINS

BRANCH_STATUSES = ("active", "open_pr", "merged", "archived")
MESSAGE_ROLES = (
    "system",
    "user",
    "assistant",
    "steer",
    "handoff",
    "squash_commit",
    "rebase_sync",
    "compaction",
)
MR_OPEN_STATUSES = ("analyzing", "ready", "conflicted", "blocked_by_drift")
MR_STATUSES = (*MR_OPEN_STATUSES, "merged", "rejected", "reverted")


class Branch(Base):
    __tablename__ = "branches"
    __table_args__ = (
        one_of("visibility", ("private", "team")),
        one_of("domain_role", DOMAINS),
        one_of("status", BRANCH_STATUSES),
        Index(None, "workspace_id", "created_at", "id"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    title: Mapped[str] = mapped_column(String(200))
    domain_role: Mapped[str] = mapped_column(String(16), default="general", server_default="general")
    # Globs such as "frontend/**". Empty: the branch may write any file no other branch owns.
    owned_paths: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default=text("'{}'::text[]")
    )
    parent_branch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("branches.id"))
    # Plain UUIDs, not FKs: messages reference branches, and a second cycle buys nothing here.
    fork_message_id: Mapped[uuid.UUID | None]
    head_message_id: Mapped[uuid.UUID | None]
    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    base_main_version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    assigned_to_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    visibility: Mapped[str] = mapped_column(String(16), default="team", server_default="team")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    model_provider: Mapped[str] = mapped_column(String(32))
    model_name: Mapped[str] = mapped_column(String(128))
    branch_cap_micro_usd: Mapped[MicroUsd | None]
    branch_used_micro_usd: Mapped[MicroUsdZero]
    branch_reserved_micro_usd: Mapped[MicroUsdZero]
    deleted_at: Mapped[Timestamp | None]
    created_at: Mapped[CreatedAt]


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        one_of("role", MESSAGE_ROLES),
        CheckConstraint("parent_message_id IS DISTINCT FROM id", name="parent_not_self"),
        Index(None, "parent_message_id"),
        Index(None, "branch_id", "created_at"),
        Index(None, "workspace_id", "created_at"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    parent_message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id"))
    origin_message_id: Mapped[uuid.UUID | None]
    role: Mapped[str] = mapped_column(String(16))
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    content: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    # `metadata` is reserved on declarative classes, so the attribute is `meta`.
    meta: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[CreatedAt]


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        one_of("status", ("active", "superseded")),
        Index(None, "workspace_id", "status", "topic_key"),
        Index(None, "workspace_id", "created_at", "id"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    source_branch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("branches.id"))
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id"))
    # Which merge introduced the row, so a revert can undo exactly its own decisions.
    merge_request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("merge_requests.id"))
    topic_key: Mapped[str] = mapped_column(Text)
    statement: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("decisions.id"))
    created_at: Mapped[CreatedAt]


class MergeRequest(Base):
    __tablename__ = "merge_requests"
    __table_args__ = (
        one_of("mode", ("squash", "cherry_pick")),
        one_of("status", MR_STATUSES),
        Index(None, "workspace_id", "created_at", "id"),
        Index(None, "target_branch_id", "merged_version"),
        # One open merge request per source branch, enforced by the database.
        Index(
            "uq_merge_requests_open_source",
            "source_branch_id",
            unique=True,
            postgresql_where=text("status IN ('analyzing', 'ready', 'conflicted', 'blocked_by_drift')"),
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    source_branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    target_branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    target_base_ver: Mapped[int]
    previous_target_head_id: Mapped[uuid.UUID | None]
    mode: Mapped[str] = mapped_column(String(16))
    selected_msg_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), default=list, server_default=text("'{}'::uuid[]")
    )
    # What approval will change in the contract ledger: [{contract_type, contract_key, action, ...}]
    proposed_contract_changes: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    squash_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    conflict_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), default="analyzing", server_default="analyzing")
    # Target versions produced by the merge and by its revert; rebase reads these.
    merged_version: Mapped[int | None]
    reverted_version: Mapped[int | None]
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[CreatedAt]
    merged_at: Mapped[Timestamp | None]
