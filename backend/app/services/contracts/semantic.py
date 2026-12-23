"""The second half of the drift engine: a cheap model compares wording that no schema can express."""

import logging
import uuid
from typing import Any

from app.models import Branch
from app.services.contracts.engine import conflict_findings
from app.services.contracts.validator import Finding
from app.services.merge.analysis import NeedsHumanReview, judge
from app.services.merge.prompts import slug

logger = logging.getLogger(__name__)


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
