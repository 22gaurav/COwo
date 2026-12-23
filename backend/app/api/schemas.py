import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Email = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
]
Role = Literal["owner", "admin", "editor", "viewer"]
DomainRole = Literal["frontend", "backend", "security", "infra", "general"]
BillingMode = Literal["workspace_subscription", "workspace_byok", "user_byok"]
Cap = Annotated[int, Field(ge=0, le=10**15)]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class UserOut(Out):
    id: uuid.UUID
    email: str
    display_name: str


class WorkspaceCreate(In):
    name: Name


class WorkspacePatch(In):
    name: Name | None = None
    shared_context: Annotated[str, Field(max_length=40_000)] | None = None
    default_provider: str | None = None
    default_model: str | None = None
    allow_editor_merge_approve: bool | None = None
    enforce_path_ownership: bool | None = None


class WorkspaceOut(Out):
    id: uuid.UUID
    name: str
    main_branch_id: uuid.UUID
    billing_mode: BillingMode
    fallback_to_byok: bool
    default_provider: str
    default_model: str
    allow_downgrade_on_low_credits: bool
    allow_editor_merge_approve: bool
    enforce_path_ownership: bool
    shared_context: str
    created_at: datetime


class MemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    role: Role
    domain_role: DomainRole
    status: str
    member_monthly_cap_micro_usd: int | None
    joined_at: datetime


class WorkspaceDetail(BaseModel):
    workspace: WorkspaceOut
    my_role: Role
    members: list[MemberOut]


class MemberInvite(In):
    email: Email
    display_name: Name | None = None
    role: Literal["admin", "editor", "viewer"] = "editor"
    domain_role: DomainRole = "general"


class MemberPatch(In):
    role: Role | None = None
    domain_role: DomainRole | None = None
    member_monthly_cap_micro_usd: Cap | None = None


class MemberRemoved(BaseModel):
    user_id: uuid.UUID
    reassigned_branch_ids: list[uuid.UUID]


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


class AuditOut(Out):
    id: uuid.UUID
    actor_id: uuid.UUID | None
    action: str
    target_type: str
    target_id: uuid.UUID | None
    payload: dict[str, Any]
    created_at: datetime


__all__ = ["SecretStr"]
