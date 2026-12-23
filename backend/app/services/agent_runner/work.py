"""What an `execute` step hands back: prose, plus one fenced `cowo` block that the server can check."""

import re
from dataclasses import dataclass, field
from typing import Annotated

from pydantic import AfterValidator, Field, ValidationError

from app.core.paths import repo_path
from app.services.contracts.schemas import Proposal, Shape

_BLOCK = re.compile(r"```cowo[ \t]*\n(.*?)\n?```", re.DOTALL)
_OPENED = re.compile(r"```cowo\b")
MAX_FILE_CHARS = 100_000


class DraftFile(Shape):
    path: Annotated[str, Field(max_length=300), AfterValidator(repo_path)]
    content: Annotated[str, Field(max_length=MAX_FILE_CHARS)]


class ClaimedDecision(Shape):
    topic_key: Annotated[str, Field(min_length=1, max_length=120)]
    statement: Annotated[str, Field(min_length=1, max_length=2000)]


class WorkBlock(Shape):
    contracts: Annotated[list[Proposal], Field(max_length=50)] = []
    files: Annotated[list[DraftFile], Field(max_length=20)] = []
    decisions: Annotated[list[ClaimedDecision], Field(max_length=20)] = []
    done: bool = True


@dataclass(frozen=True)
class Work:
    block: WorkBlock = field(default_factory=WorkBlock)
    unreadable: bool = False


def parse_work(output: str) -> Work:
    """Strict. A block that does not validate is never half-applied: a person looks at it instead."""
    blocks = _BLOCK.findall(output)
    if not blocks:
        return Work(unreadable=bool(_OPENED.search(output)))  # opened but cut off
    merged = WorkBlock()
    try:
        for raw in blocks:
            block = WorkBlock.model_validate_json(raw)
            merged = WorkBlock(
                contracts=[*merged.contracts, *block.contracts],
                files=[*merged.files, *block.files],
                decisions=[*merged.decisions, *block.decisions],
                done=block.done,
            )
    except (ValidationError, RecursionError):
        return Work(unreadable=True)
    return Work(merged)
