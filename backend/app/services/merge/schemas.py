"""Shapes for the merge pipeline.

The JSON schemas are sent to the model. The Pydantic models then validate what comes back, strictly:
unknown fields, unknown references and wrong types all fail, and a failure means human review.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Classification = Literal["NO_CONFLICT", "EXTENSION", "AMBIGUITY", "CONTRADICTION"]
Statement = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Reference = Annotated[str, StringConstraints(pattern=r"^[md]\d{1,5}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Point(Strict):
    statement: Statement
    evidence_message_ids: list[Reference]


class Claim(Point):
    topic_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Extraction(Strict):
    decisions: Annotated[list[Claim], Field(max_length=100)]
    facts: Annotated[list[Point], Field(max_length=100)]
    constraints: Annotated[list[Claim], Field(max_length=100)]
    open_questions: Annotated[list[Point], Field(max_length=100)]
    evidence_message_ids: list[Reference]


class Assessment(Strict):
    claim_index: Annotated[int, Field(ge=0)]
    decision_id: Reference
    classification: Classification
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]


class Judgement(Strict):
    assessments: Annotated[list[Assessment], Field(max_length=1000)]


def _object(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _array(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


_STRING = {"type": "string"}
_REFS = _array(_STRING)
_CLAIM = _object(topic_key=_STRING, statement=_STRING, evidence_message_ids=_REFS)
_POINT = _object(statement=_STRING, evidence_message_ids=_REFS)

EXTRACTION_SCHEMA = _object(
    decisions=_array(_CLAIM),
    facts=_array(_POINT),
    constraints=_array(_CLAIM),
    open_questions=_array(_POINT),
    evidence_message_ids=_REFS,
)
JUDGEMENT_SCHEMA = _object(
    assessments=_array(
        _object(
            claim_index={"type": "integer"},
            decision_id=_STRING,
            classification={
                "type": "string",
                "enum": ["NO_CONFLICT", "EXTENSION", "AMBIGUITY", "CONTRADICTION"],
            },
            reason=_STRING,
        )
    )
)
