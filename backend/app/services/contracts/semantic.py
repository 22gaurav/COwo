"""The second half of the drift engine: a cheap model compares wording that no schema can express."""

import logging
import uuid
from typing import Any

from app.models import Branch
from app.services.contracts.validator import Finding
from app.services.merge.analysis import NeedsHumanReview, judge
from app.services.merge.prompts import slug

logger = logging.getLogger(__name__)


def conflict_findings(report: list[dict[str, Any]]) -> list[Finding]:
    """`report`: judged pairs. Contradictions warn, unclear pairs inform. Neither blocks: a person decides."""
    findings = []
    for item in report:
        severity = {"CONTRADICTION": "warning", "AMBIGUITY": "info"}.get(item["classification"])
        if severity is None or item["decision_id"] is None:
            continue
        proposed, existing = item["proposed_statement"], item["existing_statement"]
        diff = {
            "kind": item["classification"].lower(),
            "path": item["topic_key"],
            "expected": existing,
            "proposed": proposed,
        }
        verb = "contradicts" if severity == "warning" else "may not fit"
        message = f"[{item['topic_key']}] “{proposed}” {verb} the recorded decision “{existing}”"
        findings.append(Finding("SEMANTIC_CONFLICT", severity, message, diff=diff))
    return findings


async def check_decisions(
    branch: Branch, claims: list[dict[str, Any]], *, payer_id: uuid.UUID
) -> list[Finding] | None:
    """None when the check could not run. The merge check looks at the same decisions again."""
    claims = [{"topic_key": slug(c["topic_key"]), "statement": c["statement"]} for c in claims]
    try:
        return conflict_findings(await judge(branch.workspace_id, branch, claims, payer_id))
    except NeedsHumanReview as exc:
        logger.info("semantic check skipped: %s", exc)
        return None
