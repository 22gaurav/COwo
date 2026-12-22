import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.api.schemas import Cap, In, Name

Visibility = Literal["private", "team"]


class ForkIn(In):
    title: Name
    visibility: Visibility = "team"
    from_message_id: uuid.UUID | None = None
    model_provider: str | None = None
    model_name: str | None = None
    assigned_to_user_id: uuid.UUID | None = None


class BranchPatch(In):
    title: Name | None = None
    visibility: Visibility | None = None
    # Sharing a private branch reveals its whole history, so the client must say it asked.
    confirm_visibility_change: bool = False
    assigned_to_user_id: uuid.UUID | None = None
    model_provider: str | None = None
    model_name: str | None = None
    branch_cap_micro_usd: Cap | None = None
    status: Literal["draft", "archived"] | None = None


class BranchOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    title: str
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
    status: Literal["draft", "open_pr", "merged", "archived"]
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
