"""Deterministic $0 provider for local development, CI and concurrency tests."""

import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import Any

from app.core.config import get_settings
from app.services.llm_router.mock_agent import agent_reply
from app.services.llm_router.providers import LLMProvider
from app.services.llm_router.tokens import estimate_tokens
from app.services.llm_router.types import Finished, LLMRequest, ProviderEvent, TextDelta, Usage, UsageUpdate

_LABELLED = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(decision|fact|constraint|question)\s*(?:[\[(]([^\])]+)[\])])?\s*:\s*(.+?)\s*$"
)
_CONTRACT = re.compile(r"(?im)^\s*(?:[-*]\s*)?contract\s*\(([^)]+)\)\s*:\s*(.+?)\s*$")
_IMPLICIT = re.compile(
    r"(?i)\b(?:we (?:decided|agreed|chose|will use|will go with)|let'?s (?:use|go with)|decided to)\b[^.!?\n]*"  # noqa: E501
)
_TOPICS = {
    "database": ("postgres", "mysql", "mongo", "sqlite", "database", " db"),
    "auth": ("auth", "login", "clerk", "jwt", "oauth", "password"),
    "frontend": ("next.js", "react", "vue", "svelte", "frontend", "tailwind"),
    "backend": ("fastapi", "django", "express", "backend", "flask"),
    "hosting": ("azure", "aws", "vercel", "hosting", "deploy"),
    "pricing": ("price", "pricing", "billing", "subscription"),
}
_TENTATIVE = ("maybe", "perhaps", "consider", "possibly", "might", "?")


def _topic(statement: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    lowered = f" {statement.lower()}"
    return next((t for t, words in _TOPICS.items() if any(w in lowered for w in words)), "general")


def _extract(payload: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "decisions": [],
        "contracts": [],
        "facts": [],
        "constraints": [],
        "open_questions": [],
        "evidence_message_ids": [],
    }
    for message in payload.get("messages", []):
        if message["role"] != "user":
            continue
        found = False
        content = message["content"]
        for kind, topic, text in _LABELLED.findall(content):
            found = True
            if kind.lower() in ("decision", "constraint"):
                claim = {
                    "topic_key": _topic(text, topic),
                    "statement": text,
                    "evidence_message_ids": [message["id"]],
                }
                out[f"{kind.lower()}s"].append(claim)
            else:
                point = {"statement": text, "evidence_message_ids": [message["id"]]}
                out["facts" if kind.lower() == "fact" else "open_questions"].append(point)
        for key, listed in _CONTRACT.findall(content):
            found = True
            out["contracts"].append(_contract(key.strip(), listed, message["id"]))
        if not found:
            for match in _IMPLICIT.finditer(content):
                found = True
                text = match.group(0).strip()
                out["decisions"].append(
                    {
                        "topic_key": _topic(text, None),
                        "statement": text,
                        "evidence_message_ids": [message["id"]],
                    }
                )
        if found:
            out["evidence_message_ids"].append(message["id"])
    return out


def _contract(key: str, listed: str, message_id: str) -> dict[str, Any]:
    """`Contract (POST /api/v1/logout): ok:boolean, reason?:string`"""
    fields = []
    for part in listed.split(","):
        name, _, kind = part.strip().partition(":")
        fields.append(
            {
                "name": name.removesuffix("?"),
                "type": kind.strip() or "string",
                "required": not name.endswith("?"),
                "nullable": False,
            }
        )
    kinds = {"table:": "db_table", "env:": "env_var", "type:": "shared_type"}
    return {
        "contract_type": next((v for k, v in kinds.items() if key.startswith(k)), "api_route"),
        "contract_key": key,
        "action": "define",
        "auth": "unspecified",
        "request_fields": [],
        "fields": fields,
        "evidence_message_ids": [message_id],
    }


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


def _judge(payload: dict[str, Any]) -> dict[str, Any]:
    results = []
    for claim in payload.get("claims", []):
        for decision in payload.get("decisions", []):
            if claim["topic_key"] != decision["topic_key"]:
                continue
            new, old = _norm(claim["statement"]), _norm(decision["statement"])
            if new == old:
                verdict, reason = "NO_CONFLICT", "Both statements say the same thing."
            elif any(word in claim["statement"].lower() for word in _TENTATIVE):
                verdict, reason = "AMBIGUITY", "The new statement is tentative."
            elif old in new:
                verdict, reason = "EXTENSION", "The new statement adds detail to the existing decision."
            else:
                verdict, reason = "CONTRADICTION", "Both cover the same topic but say different things."
            results.append(
                {
                    "claim_index": claim["index"],
                    "decision_id": decision["id"],
                    "classification": verdict,
                    "reason": reason,
                }
            )
    return {"assessments": results}


def _chat(request: LLMRequest) -> str:
    plan = request.plan
    prompt = plan.volatile[-1].content if plan.volatile else ""
    topic = " ".join(prompt.split())[:160]
    earlier = len(plan.shared) + len(plan.volatile) - 1
    return (
        f"This is a simulated reply, so no model was called. You wrote: “{topic}”. "
        f"I can see {earlier} earlier message{'' if earlier == 1 else 's'} in this thread. "
        "To record an outcome for the team, write a line such as “Decision (database): Use Postgres”, "
        "then open a merge request. The merge check reads those lines and compares them with the "
        "decisions already on main."
    )


def _compact(request: LLMRequest) -> str:
    lines = [
        f"- {m['author']}: {' '.join(m['content'].split())[:200]}" for m in request.mock_payload["messages"]
    ]
    return "Summary of the earlier conversation:\n" + "\n".join(lines[-40:])


class MockLLMProvider(LLMProvider):
    name = "mock"

    def __init__(self) -> None:
        self._seen: OrderedDict[str, None] = OrderedDict()

    def _cache_split(self, request: LLMRequest, model: str) -> tuple[int, int]:
        """(read, written) tokens for layers 1-3, as a provider with exact prefix caching reports them."""
        if not request.use_cache:
            return 0, 0
        digest = hashlib.sha256(model.encode())
        read = total = 0
        for part in (request.plan.system_text, *(f"{m.role}:{m.content}" for m in request.plan.shared)):
            digest.update(b"\x1f" + part.encode())
            total += estimate_tokens(part)
            prefix = digest.hexdigest()
            if prefix in self._seen:
                read = total
            self._seen[prefix] = None
            self._seen.move_to_end(prefix)
        while len(self._seen) > 5000:
            self._seen.popitem(last=False)
        return read, total - read

    async def stream(self, request: LLMRequest, model: str, api_key: str) -> AsyncIterator[ProviderEvent]:
        read, written = self._cache_split(request, model)
        messages = (
            request.plan.volatile if request.use_cache else (*request.plan.shared, *request.plan.volatile)
        )
        fresh = sum(estimate_tokens(m.content) for m in messages)
        yield UsageUpdate(Usage(fresh, read, written, 0))

        if request.task in ("extract", "judge"):
            result = (_extract if request.task == "extract" else _judge)(request.mock_payload)
            pieces = [json.dumps(result)]
        else:
            if request.task == "agent":
                await asyncio.sleep(get_settings().mock_step_delay_ms / 1000)
                text = agent_reply(request.mock_payload)
            else:
                text = _compact(request) if request.task == "compact" else _chat(request)
            pieces = re.findall(r"\S+\s*", text)

        produced = 0
        for piece in pieces:
            await asyncio.sleep(get_settings().mock_token_delay_ms / 1000)
            tokens = estimate_tokens(piece)
            if request.json_schema is None and produced + tokens > request.max_output_tokens:
                yield Finished("length")
                return
            produced += tokens
            yield TextDelta(piece)
            yield UsageUpdate(Usage(fresh, read, written, produced))
        yield Finished("stop")
