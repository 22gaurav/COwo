"""The contract ledger on main, what each branch proposes against it, and the drift between the two."""

import uuid
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, Timestamp, UuidPk, one_of
from app.models.core import DOMAINS

CONTRACT_TYPES = ("api_route", "db_table", "env_var", "shared_type")
ALERT_TYPES = (
    "BREAKING_API_CHANGE",
    "DB_SCHEMA_DRIFT",
    "ENV_VAR_MISSING",
    "SECURITY_INVARIANT_VIOLATION",
    "SEMANTIC_CONFLICT",
    "PATH_OWNERSHIP_OVERLAP",
)


class Contract(Base):
    """A versioned ledger entry. A change supersedes the active row and inserts the next version."""

    __tablename__ = "contracts"
    __table_args__ = (
        one_of("contract_type", CONTRACT_TYPES),
        one_of("status", ("active", "superseded")),
        one_of("owner_domain", DOMAINS),
        Index(None, "workspace_id", "status", "contract_type", "contract_key"),
        Index(None, "workspace_id", "created_at", "id"),
        Index(
            "uq_contracts_active_key",
            "workspace_id",
            "contract_type",
            "contract_key",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    contract_type: Mapped[str] = mapped_column(String(16))
    contract_key: Mapped[str] = mapped_column(Text)
    schema_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    owner_branch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("branches.id"))
    owner_domain: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("contracts.id"))
    # Which merge added the row and which one retired it, so a revert undoes exactly its own changes.
    merge_request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("merge_requests.id"))
    retired_by_merge_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("merge_requests.id"))
    created_at: Mapped[CreatedAt]


class BranchContract(Base):
    """A branch's working copy: the contracts it defines, removes, or relies on."""

    __tablename__ = "branch_contracts"
    __table_args__ = (
        UniqueConstraint("branch_id", "contract_type", "contract_key"),
        one_of("contract_type", CONTRACT_TYPES),
        one_of("action", ("define", "use", "remove")),
        Index(None, "workspace_id", "contract_type", "contract_key"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    contract_type: Mapped[str] = mapped_column(String(16))
    contract_key: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(16))
    # For `use`: only the parts this branch reads or sends.
    schema_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[Timestamp] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SecurityInvariant(Base):
    __tablename__ = "security_invariants"
    __table_args__ = (
        one_of("severity", ("blocker", "warning")),
        one_of("status", ("active", "disabled")),
        one_of("owner_domain", DOMAINS),
        UniqueConstraint("workspace_id", "rule_key"),
        Index(None, "workspace_id", "status"),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    rule_key: Mapped[str] = mapped_column(String(120))
    severity: Mapped[str] = mapped_column(String(16))
    statement: Mapped[str] = mapped_column(Text)
    rule_spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    owner_domain: Mapped[str] = mapped_column(String(16), default="security", server_default="security")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    created_at: Mapped[CreatedAt]


class DriftAlert(Base):
    __tablename__ = "drift_alerts"
    __table_args__ = (
        one_of("alert_type", ALERT_TYPES),
        one_of("severity", ("blocker", "warning", "info")),
        one_of("status", ("open", "resolved", "overridden")),
        Index(None, "workspace_id", "status", "severity"),
        Index(None, "workspace_id", "created_at", "id"),
        # The same problem on the same branch is one alert, however often the check runs.
        Index(
            "uq_drift_alerts_live",
            "source_branch_id",
            "fingerprint",
            unique=True,
            postgresql_where=text("status IN ('open', 'overridden')"),
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    source_branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    source_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id"))
    source_step_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("run_steps.id"))
    affected_branch_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), default=list, server_default=text("'{}'::uuid[]")
    )
    alert_type: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(16))
    contract_key: Mapped[str | None] = mapped_column(Text)
    invariant_rule_key: Mapped[str | None] = mapped_column(String(120))
    fingerprint: Mapped[str] = mapped_column(String(64))
    diff_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    overridden_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    override_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[CreatedAt]


class WorkspaceArtifact(Base):
    """Files drafted in a branch of a new project. Not a replacement for a Git repository."""

    __tablename__ = "workspace_artifacts"
    __table_args__ = (UniqueConstraint("branch_id", "file_path"),)

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    file_path: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    is_merged: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    updated_at: Mapped[Timestamp] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
