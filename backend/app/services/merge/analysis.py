"""Stages 1 and 2: extract the outcome of a branch, then check it against main.

The contract and security check is deterministic and always runs. The model-based comparison of decisions
comes second, and when it fails, a person reviews instead."""

import json
import logging
import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import session_scope
from app.models import Branch, Decision, MergeRequest, Message
from app.services.billing.background import billed_completion
from app.services.contracts import engine
from app.services.contracts.ledger import active_contracts, planned_changes, record_proposals
from app.services.contracts.schemas import Proposal
from app.services.dag.ancestry import branch_delta
from app.services.dag.branches import lock_branch, main_branch
from app.services.llm_router.prompt import plan_tokens
from app.services.llm_router.types import LLMRequest, ProviderError
from app.services.merge.gate import status_for
from app.services.merge.prompts import extract_request, judge_request, slug
from app.services.merge.schemas import Extraction, Judgement, Strict
from app.services.merge.scope import scoped_proposals
from app.services.people import display_names
from app.services.realtime.hub import hub
from app.workers.queue import job

logger = logging.getLogger(__name__)
ANALYZE_JOB = "analyze_merge_request"
CONVERSATION_ROLES = ("user", "assistant")
MAX_LEDGER_CONTEXT = 50


class NeedsHumanReview(Exception):
    """The automatic check could not be trusted. The message is shown to the reviewer."""


def conversation(messages: Sequence[Message]) -> list[Message]:
    return [m for m in messages if m.role in CONVERSATION_ROLES and m.content.strip()]


async def semantic_candidates(_db: AsyncSession, _claims: Sequence[dict[str, Any]]) -> list[Decision]:
    """Hook for pgvector top-k retrieval, once `decisions.embedding` exists (see migration 0001)."""
    return []


async def relevant_decisions(
    db: AsyncSession, workspace_id: uuid.UUID, claims: Sequence[dict[str, Any]]
) -> list[Decision]:
    active = select(Decision).where(Decision.workspace_id == workspace_id, Decision.status == "active")
    newest = active.order_by(Decision.created_at.desc(), Decision.id.desc())
    recent = list(await db.scalars(newest.limit(MAX_LEDGER_CONTEXT + 1)))
    if len(recent) <= MAX_LEDGER_CONTEXT:
        return recent
    # A large ledger is narrowed to decisions on the same topics.
    topics = {c["topic_key"] for c in claims}
    matching = (
        list(await db.scalars(newest.where(or_(*(Decision.topic_key == t for t in topics)))))
        if topics
        else []
    )
    found = {d.id: d for d in (*matching, *await semantic_candidates(db, claims))}
    return list(found.values())


def _parse[T: Strict](text: str, schema: type[T]) -> T:
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        # Validation messages quote the input, so only their number is logged.
        logger.warning("model output failed validation: %d errors", exc.error_count())
        raise NeedsHumanReview("The automatic check returned an answer that could not be verified.") from None


async def _ask(
    workspace_id: uuid.UUID, source: Branch, payer_id: uuid.UUID, request: LLMRequest, *, first: bool
) -> Any:
    if plan_tokens(request.plan) > get_settings().context_budget_tokens:
        raise NeedsHumanReview(
            "This branch is too long to check automatically. Try a cherry-pick of a few messages."
        )
    try:
        return await billed_completion(
            workspace_id=workspace_id,
            user_id=payer_id,
            branch_id=source.id,
            provider=source.model_provider,
            request=request,
            counts_as_turn=first,
        )
    except (AppError, ProviderError) as exc:
        raise NeedsHumanReview(f"The automatic check could not run: {exc.message}") from exc


def _resolve(items: list[dict[str, Any]], refs: dict[str, str]) -> list[dict[str, Any]]:
    """Replace short refs with real message ids. An unknown ref means the model made something up."""
    for item in items:
        if not all(ref in refs for ref in item["evidence_message_ids"]):
            raise NeedsHumanReview("The automatic check cited a message that does not exist.")
        item["evidence_message_ids"] = [refs[ref] for ref in dict.fromkeys(item["evidence_message_ids"])]
        if "topic_key" in item:
            item["topic_key"] = slug(item["topic_key"])
    return items


async def extract(
    mr: MergeRequest, source: Branch, messages: list[Message], payer_id: uuid.UUID
) -> tuple[dict[str, Any], dict[str, str]]:
    async with session_scope() as db:
        names = await display_names(db, messages)
        topics = await db.scalars(
            select(Decision.topic_key)
            .where(Decision.workspace_id == mr.workspace_id, Decision.status == "active")
            .distinct()
            .limit(100)
        )
        request = extract_request(messages, names, list(topics))
    completion = await _ask(mr.workspace_id, source, payer_id, request, first=True)
    extraction = _parse(completion.text, Extraction)
    summary = extraction.model_dump()
    refs = {f"m{i}": str(m.id) for i, m in enumerate(messages, 1)}
    for section in ("decisions", "contracts", "facts", "constraints", "open_questions"):
        _resolve(summary[section], refs)
    try:
        # Kept in canonical form: validated here, compared by the drift engine, shown to the reviewer.
        summary["contracts"] = [
            {**c.proposal().model_dump(), "evidence_message_ids": raw["evidence_message_ids"]}
            for c, raw in zip(extraction.contracts, summary["contracts"], strict=True)
        ]
    except ValidationError:
        raise NeedsHumanReview("The automatic check described a contract that is not valid.") from None
    cited = [ref for ref in dict.fromkeys(summary["evidence_message_ids"]) if ref in refs]
    summary["evidence_message_ids"] = [refs[ref] for ref in cited]
    spec = completion.candidate.spec
    return summary, {"provider": spec.provider, "model": spec.name}


async def judge(
    workspace_id: uuid.UUID, source: Branch, claims: list[dict[str, Any]], payer_id: uuid.UUID
) -> list[dict[str, Any]]:
    """One entry per (claim, decision) overlap, and one NO_CONFLICT entry for each claim with none."""
    async with session_scope() as db:
        decisions = await relevant_decisions(db, workspace_id, claims)
    verdicts: dict[tuple[int, str], tuple[str, str]] = {}
    by_ref = {f"d{i}": d for i, d in enumerate(decisions, 1)}
    if claims and decisions:
        completion = await _ask(workspace_id, source, payer_id, judge_request(claims, decisions), first=False)
        for item in _parse(completion.text, Judgement).assessments:
            if item.decision_id not in by_ref or item.claim_index >= len(claims):
                raise NeedsHumanReview("The automatic check cited a decision that does not exist.")
            verdicts[(item.claim_index, item.decision_id)] = (item.classification, item.reason)

    report = []
    for index, claim in enumerate(claims):
        rows = []
        for ref, decision in by_ref.items():
            verdict = verdicts.get((index, ref))
            if verdict is None and decision.topic_key == claim["topic_key"]:
                # Silence is not consent: a same-topic pair the model skipped is shown to the reviewer.
                verdict = ("AMBIGUITY", "Same topic, but the automatic check did not compare these two.")
            if verdict is None:
                continue
            rows.append(
                {
                    "claim_index": index,
                    "topic_key": claim["topic_key"],
                    "proposed_statement": claim["statement"],
                    "decision_id": str(decision.id),
                    "existing_statement": decision.statement,  # quoted from the ledger, not from the model
                    "classification": verdict[0],
                    "reason": verdict[1],
                }
            )
        report += rows or [
            {
                "claim_index": index,
                "topic_key": claim["topic_key"],
                "proposed_statement": claim["statement"],
                "decision_id": None,
                "existing_statement": None,
                "classification": "NO_CONFLICT",
                "reason": "No recorded decision covers this.",
            }
        ]
    return report


def ledger_claims(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """What a merge records in the ledger, in the order that `claim_index` refers to."""
    return [*summary["decisions"], *summary["constraints"]]


@job(ANALYZE_JOB)
async def analyze(merge_request_id: str, payer_id: str) -> None:
    async with session_scope() as db:
        mr = await db.get_one(MergeRequest, uuid.UUID(merge_request_id))
        source = await db.get_one(Branch, mr.source_branch_id)
        # Read before the ledger: a merge landing in between makes this token stale, so approval is refused.
        base_version = (await main_branch(db, mr.workspace_id)).version
        source_head = source.head_message_id
        messages = conversation(await branch_delta(db, source))
    if mr.mode == "cherry_pick":
        selected = set(mr.selected_msg_ids)
        messages = [m for m in messages if m.id in selected]

    summary: dict[str, Any] | None = None
    report: dict[str, Any] = {"items": [], "manual_review": False, "source_head_id": str(source_head)}
    try:
        summary, report["checked_by"] = await extract(mr, source, messages, uuid.UUID(payer_id))
        report["items"] = await judge(mr.workspace_id, source, ledger_claims(summary), uuid.UUID(payer_id))
    except NeedsHumanReview as exc:
        report.update(manual_review=True, manual_review_reason=str(exc))
    except Exception:
        logger.exception("merge analysis crashed")
        report.update(manual_review=True, manual_review_reason="The automatic check failed unexpectedly.")

    async with session_scope() as db:
        locked = await lock_branch(db, source.id)
        if summary:
            # What an agent or a teammate recorded for a contract beats what a model read in the chat.
            found = [
                Proposal.model_validate({k: v for k, v in c.items() if k != "evidence_message_ids"})
                for c in summary["contracts"]
            ]
            await record_proposals(db, locked, found, only_new=True)
        judged = summary is not None and not report["manual_review"]
        result = await engine.check_branch(
            db, source.id, semantic=engine.conflict_findings(report["items"]) if judged else None
        )
        proposals = await scoped_proposals(db, mr, locked, summary)
        changes = planned_changes(proposals, await active_contracts(db, mr.workspace_id))
        await db.commit()
    status = status_for(report, len(result.blockers))

    async with session_scope() as db:
        saved = await db.scalar(
            update(MergeRequest)
            .where(MergeRequest.id == mr.id, MergeRequest.status == "analyzing")  # it may have been rejected
            .values(
                squash_summary=json.loads(json.dumps(summary)),
                conflict_report=report,
                proposed_contract_changes=changes,
                target_base_ver=base_version,
                status=status,
            )
            .returning(MergeRequest.id)
        )
        await db.commit()
    await engine.announce(result)
    if saved:
        await hub.branch_event(source, "pr_analyzed", {"merge_request_id": str(mr.id), "status": status})


async def recover_interrupted_analyses() -> None:
    """Jobs live in this process, so any analysis still open at startup was lost with the last one."""
    async with session_scope() as db:
        await db.execute(
            update(MergeRequest)
            .where(MergeRequest.status == "analyzing")
            .values(
                status="conflicted",
                conflict_report={
                    "items": [],
                    "manual_review": True,
                    "manual_review_reason": "The automatic check was interrupted. Run it again.",
                    "source_head_id": None,
                },
            )
        )
        await db.commit()
