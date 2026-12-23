import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from app.api.schemas import Cap, DomainRole, In, Name

Visibility = Literal["private", "team"]


def repo_path(value: str) -> str:
    """A relative path inside the project, such as `frontend/login.tsx` or the glob `frontend/**`."""
    value = value.strip().removeprefix("./")
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or any(part in ("", ".", "..") for part in value.split("/"))
        or not value.isprintable()
    ):
        raise ValueError("Use a relative path such as frontend/login.tsx")
    return value


RepoPath = Annotated[str, Field(max_length=300), AfterValidator(repo_path)]
OwnedPaths = Annotated[list[RepoPath], Field(max_length=20)]


class ForkIn(In):
    title: Name
    visibility: Visibility = "team"
    domain_role: DomainRole | None = None  # default: the team of the person forking
    owned_paths: OwnedPaths = []
    from_message_id: uuid.UUID | None = None
    model_provider: str | None = None
    model_name: str | None = None
    assigned_to_user_id: uuid.UUID | None = None


class BranchPatch(In):
    title: Name | None = None
    domain_role: DomainRole | None = None
    owned_paths: OwnedPaths | None = None
    visibility: Visibility | None = None
    # Sharing a private branch reveals its whole history, so the client must say it asked.
    confirm_visibility_change: bool = False
    assigned_to_user_id: uuid.UUID | None = None
    model_provider: str | None = None
    model_name: str | None = None
    branch_cap_micro_usd: Cap | None = None
    status: Literal["active", "archived"] | None = None


class BranchOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    title: str
    domain_role: DomainRole
    owned_paths: list[str]
    is_main: bool
    parent_branch_id: uuid.UUID | None
    fork_message_id: uuid.UUID | None
    head_message_id: uuid.UUID | None
    version: int
    base_main_version: int
    behind_main_by: int
    owner_id: uuid.UUID
    assigned_to_user_id: uuid.UUID | None
    visibility: Visibility
    status: Literal["active", "open_pr", "merged", "archived"]
    model_provider: str
    model_name: str
    branch_cap_micro_usd: int | None
    branch_used_micro_usd: int
    branch_reserved_micro_usd: int
    is_streaming: bool
    created_at: datetime


class MessageOut(BaseModel):
    id: uuid.UUID
    branch_id: uuid.UUID
    parent_message_id: uuid.UUID | None
    origin_message_id: uuid.UUID | None
    role: str
    author_id: uuid.UUID | None
    content: str
    token_count: int
    metadata: dict[str, Any]
    created_at: datetime


class SendMessage(In):
    content: Annotated[str, StringConstraints(strip_whitespace=True, max_length=60_000)] = ""
    # Ask again for a reply to the last user message, after an upstream failure.
    retry_message_id: uuid.UUID | None = Field(default=None)


class ModelOut(BaseModel):
    provider: str
    name: str
    label: str
    context_window: int
