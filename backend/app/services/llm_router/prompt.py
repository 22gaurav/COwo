"""The 4-layer, cache-ordered prompt builder.

Rule: nothing volatile (timestamps, random ids, unordered data) may enter layers 1-3. A provider's prefix
cache only matches when every byte before the breakpoint is the same as last time.
"""

import uuid
from collections.abc import Mapping, Sequence
from typing import Any
from xml.sax.saxutils import escape

from app.models import Message
from app.services.llm_router.tokens import estimate_tokens
from app.services.llm_router.types import PromptMessage, PromptPlan

SYSTEM_PROMPT = """You are the shared assistant in a team workspace. Several people write in the same thread; \
each user message starts with its author's name in square brackets. Do not add a name to your own replies.

The team works on branches of one main thread and merges outcomes back. Some messages are records, not requests:
- <merged_into_main> holds an outcome the team approved. Treat its decisions as settled unless someone reopens them.
- <updates_from_main> holds outcomes merged after this branch was created. They override earlier statements.
- <conversation_summary> replaces older messages that no longer fit.

Answer the latest message directly. When the team settles something, state it in one clear sentence so it can be \
recorded as a decision."""

# Alphabetical order is part of the cache contract. The MVP offers no tools.
TOOLS: tuple[dict[str, Any], ...] = ()

_RECORD_TAGS = {
    "squash_commit": "merged_into_main",
    "rebase_sync": "updates_from_main",
    "compaction": "conversation_summary",
    "system": "workspace_note",
}


def render(message: Message, names: Mapping[uuid.UUID, str]) -> PromptMessage | None:
    if not message.content.strip():
        return None  # an aborted reply with no text; some providers reject empty content
    if message.role == "assistant":
        return PromptMessage("assistant", message.content)
    if tag := _RECORD_TAGS.get(message.role):
        return PromptMessage("user", f"<{tag}>\n{message.content}\n</{tag}>")
    name = names.get(message.author_id, "Teammate") if message.author_id else "Teammate"
    return PromptMessage("user", f"[{name}] {message.content}")


def build_plan(
    ancestry: Sequence[Message],
    *,
    fork_message_id: uuid.UUID | None,
    is_main: bool,
    workspace_context: str,
    names: Mapping[uuid.UUID, str],
    tools: Sequence[dict[str, Any]] = TOOLS,
) -> PromptPlan:
    """`ancestry` is oldest first and already ends with the new user prompt."""
    if is_main:
        split = max(0, len(ancestry) - 1)
    else:
        # After a branch compaction the fork point is no longer in the window: everything is branch tail.
        split = next((i + 1 for i, m in enumerate(ancestry) if m.id == fork_message_id), 0)

    def layer(messages: Sequence[Message]) -> tuple[PromptMessage, ...]:
        return tuple(r for m in messages if (r := render(m, names)) is not None)

    context = workspace_context.strip()
    return PromptPlan(
        system=SYSTEM_PROMPT,
        tools=tuple(sorted(tools, key=lambda t: t["name"])),
        workspace_context=f"<workspace_documents>\n{escape(context)}\n</workspace_documents>"
        if context
        else "",
        shared=layer(ancestry[:split]),
        volatile=layer(ancestry[split:]),
    )


def plan_tokens(plan: PromptPlan) -> int:
    overhead_per_message = 6
    messages = (*plan.shared, *plan.volatile)
    return estimate_tokens(plan.system_text) + sum(
        estimate_tokens(m.content) + overhead_per_message for m in messages
    )
