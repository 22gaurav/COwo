"""Live agent runs. Every step is a row, so a restart never loses a completed one."""

import uuid
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, Timestamp, UuidPk, one_of
from app.models.core import DOMAINS

RUN_OPEN_STATUSES = ("queued", "running", "paused", "awaiting_handoff", "awaiting_approval")
RUN_STATUSES = (*RUN_OPEN_STATUSES, "completed", "failed", "canceled")
STEP_TYPES = ("plan", "execute", "tool_call", "contract_check", "artifact_write", "approval_gate", "summary")
STEP_STATUSES = ("running", "completed", "failed", "canceled")
_OPEN = ", ".join(f"'{s}'" for s in RUN_OPEN_STATUSES)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        one_of("status", RUN_STATUSES),
        one_of("handoff_target_domain", DOMAINS),
        Index(None, "workspace_id", "status"),
        Index(None, "workspace_id", "created_at", "id"),
        Index("ix_agent_runs_branch_id_created_at", "branch_id", text("created_at DESC")),
        # A branch is one shared session, so it has at most one unfinished run.
        Index(
            "uq_agent_runs_open_branch",
            "branch_id",
            unique=True,
            postgresql_where=text(f"status IN ({_OPEN})"),
        ),
    )

    id: Mapped[UuidPk]
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    goal: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="queued", server_default="queued")
    # Whose budget and key the next step uses.
    current_driver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    handoff_target_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    handoff_target_domain: Mapped[str | None] = mapped_column(String(16))
    handoff_note: Mapped[str | None] = mapped_column(Text)
    next_steer_seq: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    current_step_index: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    max_steps: Mapped[int] = mapped_column(default=12, server_default=text("12"))
    pending_approval_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Bumped by every change of status or driver. Hand-off and claim must name the version they saw.
    state_version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    error_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[Timestamp] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RunStep(Base):
    __tablename__ = "run_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "step_index"),
        one_of("step_type", STEP_TYPES),
        one_of("status", STEP_STATUSES),
        Index(None, "workspace_id", "started_at"),
    )

    id: Mapped[UuidPk]
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    branch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("branches.id"))
    step_index: Mapped[int]
    step_type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    actor_driver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    input_summary: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    output_content: Mapped[str] = mapped_column(Text, default="", server_default="")
    proposed_contracts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    # Token counts, cost and `aborted` when the step was interrupted.
    token_usage: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[CreatedAt]
    completed_at: Mapped[Timestamp | None]


class SteerMessage(Base):
    __tablename__ = "steer_messages"
    __table_args__ = (UniqueConstraint("run_id", "seq"),)

    id: Mapped[UuidPk]
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    seq: Mapped[int]  # assigned under the run's row lock: 1, 2, 3, ...
    content: Mapped[str] = mapped_column(Text)
    consumed_at_step_index: Mapped[int | None]
    created_at: Mapped[CreatedAt]
