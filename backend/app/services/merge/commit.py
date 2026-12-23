"""Stage 3: the atomic merge commit, its revert, and the cache-safe branch sync."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, not_found
from app.core.ids import uuid7
from app.models import Branch, Decision, DriftAlert, MergeRequest, Message, WorkspaceArtifact
from app.services.audit import record_audit
from app.services.contracts.engine import check_branch
from app.services.contracts.ledger import (
    active_contracts,
    describe_changes,
    planned_changes,
    undo_merge,
    write_contract,
)
from app.services.dag.ancestry import branch_delta
from app.services.dag.branches import append_message, lock_branch, main_branch
from app.services.merge.analysis import conversation, ledger_claims
from app.services.merge.gate import CHECKED
from app.services.merge.scope import scoped_files, scoped_proposals
from app.services.people import display_names


@dataclass(frozen=True)
class Resolution:
    decision_id: uuid.UUID
    action: Literal["supersede", "keep_existing"]


async def lock_merge_request(db: AsyncSession, mr_id: uuid.UUID) -> MergeRequest:
    mr = await db.scalar(
        select(MergeRequest)
        .where(MergeRequest.id == mr_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if mr is None:
        raise not_found("Merge request")
    return mr


def render_summary(title: str, summary: dict[str, Any], skipped_claims: set[int]) -> str:
    claims = ledger_claims(summary)
    count = len(summary["decisions"])
    sections = [
        (
            "Decisions",
            [
                f"[{c['topic_key']}] {c['statement']}"
                for i, c in enumerate(claims)
                if i < count and i not in skipped_claims
            ],
        ),
        (
            "Constraints",
            [
                f"[{c['topic_key']}] {c['statement']}"
                for i, c in enumerate(claims)
                if i >= count and i not in skipped_claims
            ],
        ),
        ("Facts", [p["statement"] for p in summary["facts"]]),
        ("Open questions", [p["statement"] for p in summary["open_questions"]]),
    ]
    parts = [f"Merged from “{title}”"]
    parts += [f"{name}:\n" + "\n".join(f"- {line}" for line in lines) for name, lines in sections if lines]
    if len(parts) == 1:
        parts.append("No decisions were recorded.")
    return "\n\n".join(parts)


def blocked_by_drift(blockers: list[DriftAlert]) -> AppError:
    return AppError(
        409,
        "BLOCKED_BY_DRIFT",
        "This branch still breaks a contract or a security rule. Fix it, or override each blocker.",
        {"alert_ids": [str(a.id) for a in blockers], "messages": [a.message for a in blockers]},
    )


async def approve(
    db: AsyncSession,
    mr_id: uuid.UUID,
    *,
    reviewer_id: uuid.UUID,
    resolutions: list[Resolution],
    acknowledge_manual_review: bool,
    manual_summary: str | None,
) -> tuple[MergeRequest, Branch, Branch]:
    """Optimistic concurrency under a row lock. The caller commits, or nothing happened."""
    target_id = await db.scalar(select(MergeRequest.target_branch_id).where(MergeRequest.id == mr_id))
    if target_id is None:
        raise not_found("Merge request")
    target = await lock_branch(db, target_id)  # SELECT ... FOR UPDATE: one approval at a time
    mr = await lock_merge_request(db, mr_id)
    if mr.status not in CHECKED:
        raise AppError(409, "NOT_MERGEABLE", f"This merge request is {mr.status}")
    if target.version != mr.target_base_ver:
        raise AppError(
            409,
            "STALE_TARGET_VERSION",
            "main has changed since this was checked. Run the conflict check again.",
            {"checked_version": mr.target_base_ver, "current_version": target.version},
        )
    source = await lock_branch(db, mr.source_branch_id)
    report = mr.conflict_report or {}
    if (
        str(source.head_message_id) != report.get("source_head_id")
        and report.get("source_head_id") is not None
    ):
        raise AppError(
            409,
            "STALE_SOURCE_HEAD",
            "The branch has new messages since this was checked. Run the check again.",
        )
    if report.get("manual_review") and not acknowledge_manual_review:
        raise AppError(
            409,
            "MANUAL_REVIEW_REQUIRED",
            "The automatic check did not complete. Confirm that you reviewed the branch.",
        )
    if mr.squash_summary is None and mr.mode == "squash" and not manual_summary:
        raise AppError(
            422, "SUMMARY_REQUIRED", "Write a summary for main, because the automatic one is missing"
        )

    # The gate that counts: run again under the locks, whatever the status said a moment ago.
    if blockers := (await check_branch(db, source.id)).blockers:
        raise blocked_by_drift(blockers)
    contracts = await active_contracts(db, mr.workspace_id, lock=True)
    changes = planned_changes(await scoped_proposals(db, mr, source, mr.squash_summary), contracts)
    if changes != mr.proposed_contract_changes:
        raise AppError(
            409,
            "STALE_CONTRACTS",
            "The contracts have changed since this was checked. Run the check again.",
        )

    # Contradictions are never settled silently: each needs an explicit choice.
    choice = {r.decision_id: r.action for r in resolutions}
    skipped: set[int] = set()
    supersedes: dict[int, set[uuid.UUID]] = {}
    unresolved = []
    for item in report.get("items", []):
        if item["classification"] != "CONTRADICTION":
            continue
        decision_id = uuid.UUID(item["decision_id"])
        if decision_id not in choice:
            unresolved.append(item["decision_id"])
        elif choice[decision_id] == "keep_existing":
            skipped.add(item["claim_index"])
        else:
            supersedes.setdefault(item["claim_index"], set()).add(decision_id)
    if unresolved:
        raise AppError(
            409,
            "UNRESOLVED_CONFLICTS",
            "Choose what to do with each contradiction",
            {"decision_ids": unresolved},
        )
    cited = {uuid.UUID(i["decision_id"]) for i in report.get("items", []) if i["decision_id"]}
    active = {
        d.id: d
        for d in await db.scalars(
            select(Decision)
            .where(Decision.id.in_(cited), Decision.status == "active")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    if cited - active.keys():
        raise AppError(
            409,
            "STALE_TARGET_VERSION",
            "The decision ledger has changed since this was checked. Run the check again.",
        )

    mr.previous_target_head_id = target.head_message_id
    target.version += 1  # before inserting, so the new messages carry the new version
    meta = {"source_branch_id": str(source.id), "merge_request_id": str(mr.id)}
    copies: dict[str, uuid.UUID] = {}
    if mr.mode == "squash":
        body = manual_summary or render_summary(source.title, mr.squash_summary or {}, skipped)
        if changes:
            body += f"\n\nContract changes:\n{describe_changes(changes)}"
        record = await append_message(
            db, target, role="squash_commit", content=body, author_id=reviewer_id, meta=meta
        )
        record_id = record.id
    else:
        wanted = set(mr.selected_msg_ids)
        picked = [m for m in conversation(await branch_delta(db, source)) if m.id in wanted]
        if not picked:
            raise AppError(409, "STALE_SOURCE_HEAD", "The selected messages are no longer on the branch")
        for message in picked:
            kept = {k: message.meta[k] for k in ("provider", "model", "aborted") if k in message.meta}
            copy = await append_message(
                db,
                target,
                role=message.role,
                content=message.content,
                author_id=message.author_id,
                token_count=message.token_count,
                origin_message_id=message.origin_message_id or message.id,
                meta={**kept, **meta},
            )
            copies[str(message.id)] = copy.id
        record_id = copy.id
        if changes:
            await append_message(
                db,
                target,
                role="squash_commit",
                content=f"Contract changes from “{source.title}”:\n{describe_changes(changes)}",
                author_id=reviewer_id,
                meta=meta,
            )

    for change in changes:
        current = contracts.get((change["contract_type"], change["contract_key"]))
        await write_contract(
            db,
            mr.workspace_id,
            contract_type=change["contract_type"],
            contract_key=change["contract_key"],
            schema=change["after"],
            current=current,
            owner_domain=current.owner_domain if current else source.domain_role,
            owner_branch_id=source.id,
            merge_request_id=mr.id,
        )
    drafts = update(WorkspaceArtifact).where(WorkspaceArtifact.branch_id == source.id)
    if (files := await scoped_files(db, mr)) is not None:
        drafts = drafts.where(WorkspaceArtifact.file_path.in_(files))
    await db.execute(drafts.values(is_merged=True))

    same_topic = {(d.topic_key, d.statement.strip().lower()) for d in active.values()}
    for index, claim in enumerate(ledger_claims(mr.squash_summary) if mr.squash_summary else []):
        if index in skipped or (claim["topic_key"], claim["statement"].strip().lower()) in same_topic:
            continue
        evidence = next((copies[i] for i in claim["evidence_message_ids"] if i in copies), None)
        decision = Decision(
            id=uuid7(),
            workspace_id=mr.workspace_id,
            source_branch_id=source.id,
            source_message_id=evidence
            or next(iter(map(uuid.UUID, claim["evidence_message_ids"])), record_id),
            merge_request_id=mr.id,
            topic_key=claim["topic_key"],
            statement=claim["statement"],
        )
        db.add(decision)
        await db.flush()
        for old_id in supersedes.get(index, ()):
            active[old_id].status, active[old_id].superseded_by_id = "superseded", decision.id

    mr.status, mr.reviewer_id = "merged", reviewer_id
    mr.merged_at, mr.merged_version = datetime.now(UTC), target.version
    source.status = "merged"
    record_audit(
        db,
        workspace_id=mr.workspace_id,
        actor_id=reviewer_id,
        action="merge_request.merged",
        target_type="merge_request",
        target_id=mr.id,
        payload={
            "mode": mr.mode,
            "version": target.version,
            "resolutions": {str(k): v for k, v in choice.items()},
            "manual_review": bool(report.get("manual_review")),
            "contracts": [c["contract_key"] for c in changes],
        },
    )
    await db.flush()
    return mr, target, source


async def revert(
    db: AsyncSession, mr_id: uuid.UUID, *, actor_id: uuid.UUID
) -> tuple[MergeRequest, Branch, Branch, str, list[str]]:
    target_id = await db.scalar(select(MergeRequest.target_branch_id).where(MergeRequest.id == mr_id))
    if target_id is None:
        raise not_found("Merge request")
    target = await lock_branch(db, target_id)
    mr = await lock_merge_request(db, mr_id)
    if mr.status != "merged":
        raise AppError(409, "NOT_REVERTABLE", "Only a merged merge request can be reverted")
    source = await lock_branch(db, mr.source_branch_id)

    head = await db.get(Message, target.head_message_id) if target.head_message_id else None
    untouched = (
        target.version == mr.merged_version and head and head.meta.get("merge_request_id") == str(mr.id)
    )
    target.version += 1
    if untouched:
        # Nothing was added to main since: move the pointer back. The merged rows stay for branches
        # that already forked from them.
        target.head_message_id = mr.previous_target_head_id
        how = "pointer_restored"
    else:
        # Moving the pointer now would drop later messages, so main gets a compensating record instead.
        merged = await _merge_record(db, mr)
        await append_message(
            db,
            target,
            role="squash_commit",
            content=f"Reverted the merge of “{source.title}”. Disregard this earlier outcome:\n\n{merged}",
            author_id=actor_id,
            meta={"source_branch_id": str(source.id), "reverts_merge_request_id": str(mr.id)},
        )
        how = "compensating_commit"

    introduced = select(Decision.id).where(Decision.merge_request_id == mr.id)
    # Decisions this merge replaced are valid again, unless a later merge replaced them too.
    await db.execute(
        update(Decision)
        .where(Decision.superseded_by_id.in_(introduced), Decision.status == "superseded")
        .values(status="active", superseded_by_id=None)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(Decision)
        .where(Decision.merge_request_id == mr.id)
        .values(status="superseded")
        .execution_options(synchronize_session=False)
    )
    contract_keys = await undo_merge(db, mr.workspace_id, mr.id)
    await db.execute(
        update(WorkspaceArtifact).where(WorkspaceArtifact.branch_id == source.id).values(is_merged=False)
    )
    mr.status, mr.reverted_version = "reverted", target.version
    if source.status == "merged":
        source.status = "active"  # so the team can fix it and propose it again
    record_audit(
        db,
        workspace_id=mr.workspace_id,
        actor_id=actor_id,
        action="merge_request.reverted",
        target_type="merge_request",
        target_id=mr.id,
        payload={"how": how, "version": target.version, "contracts": contract_keys},
    )
    await db.flush()
    return mr, target, source, how, contract_keys


async def _merge_record(db: AsyncSession, mr: MergeRequest) -> str:
    """What a merge put on main, as text."""
    messages = list(
        await db.scalars(
            select(Message)
            .where(
                Message.branch_id == mr.target_branch_id,
                Message.meta["merge_request_id"].astext == str(mr.id),
            )
            .order_by(Message.id)
        )
    )
    if mr.mode == "squash":
        return "\n\n".join(m.content for m in messages)
    names = await display_names(db, messages)
    return "\n\n".join(
        f"{names.get(m.author_id, 'Teammate') if m.author_id else 'Assistant'}: {m.content}" for m in messages
    )


async def sync_branch(
    db: AsyncSession, branch_id: uuid.UUID, *, actor_id: uuid.UUID
) -> tuple[Branch, Message | None]:
    """Bring missed merges into a stale branch by appending ONE message at its tail.

    Existing messages and parent pointers are never touched, so the provider's cached prefix stays valid.
    """
    branch = await lock_branch(db, branch_id)
    main = await main_branch(db, branch.workspace_id)
    if main.id == branch.id:
        raise AppError(409, "MAIN_IS_FIXED", "main is always up to date")
    base = branch.base_main_version
    if base >= main.version:
        return branch, None
    missed = await db.scalars(
        select(MergeRequest)
        .where(
            MergeRequest.target_branch_id == main.id,
            or_(
                MergeRequest.merged_version.between(base + 1, main.version),
                MergeRequest.reverted_version.between(base + 1, main.version),
            ),
        )
        .order_by(MergeRequest.merged_version)
    )
    sections = []
    for mr in missed:
        knew_it = mr.merged_version is not None and mr.merged_version <= base
        undone = mr.reverted_version is not None and mr.reverted_version <= main.version
        if undone and not knew_it:
            continue  # merged and reverted while this branch was away: no net change
        record = await _merge_record(db, mr)
        sections.append(f"No longer valid, because the merge was reverted:\n\n{record}" if undone else record)
    text = (
        "\n\n---\n\n".join(sections) or "main changed and changed back. Nothing new applies to this branch."
    )
    branch.base_main_version = main.version  # first, so the message records the version it brings
    message = await append_message(
        db,
        branch,
        role="rebase_sync",
        content=text,
        author_id=actor_id,
        meta={"from_main_version": base, "to_main_version": main.version},
    )
    return branch, message
