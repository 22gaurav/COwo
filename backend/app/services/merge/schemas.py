"""Shapes for the merge pipeline.

The JSON schemas are sent to the model. The Pydantic models then validate what comes back, strictly:
unknown fields, unknown references and wrong types all fail, and a failure means human review.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.services.contracts.schemas import ContractType, Proposal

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


class FieldLine(Strict):
    name: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    type: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    required: bool
    nullable: bool


class ExtractedContract(Strict):
    """A flat form that every provider's strict JSON mode accepts. `proposal` turns it into the real one."""

    contract_type: ContractType
    contract_key: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    action: Literal["define", "use", "remove"]
    auth: Literal["none", "session", "bearer", "api_key", "unspecified"]
    request_fields: Annotated[list[FieldLine], Field(max_length=200)]
    fields: Annotated[list[FieldLine], Field(max_length=200)]
    evidence_message_ids: list[Reference]

    def proposal(self) -> Proposal:
        def as_map(lines: list[FieldLine]) -> dict[str, Any]:
            return {f.name: f.model_dump(exclude={"name"}) for f in lines}

        schema: dict[str, Any] = {}
        if self.contract_type == "api_route":
            schema = {"request": as_map(self.request_fields), "response": as_map(self.fields)}
            if self.auth != "unspecified":
                schema["auth"] = self.auth
        elif self.contract_type != "env_var":
            schema = {"columns" if self.contract_type == "db_table" else "fields": as_map(self.fields)}
        return Proposal(
            contract_type=self.contract_type,
            contract_key=self.contract_key,
            action=self.action,
            schema_json=schema,
        )


class Extraction(Strict):
    decisions: Annotated[list[Claim], Field(max_length=100)]
    contracts: Annotated[list[ExtractedContract], Field(max_length=100)]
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

_FIELD = _object(name=_STRING, type=_STRING, required={"type": "boolean"}, nullable={"type": "boolean"})
_CONTRACT = _object(
    contract_type={"type": "string", "enum": ["api_route", "db_table", "env_var", "shared_type"]},
    contract_key=_STRING,
    action={"type": "string", "enum": ["define", "use", "remove"]},
    auth={"type": "string", "enum": ["none", "session", "bearer", "api_key", "unspecified"]},
    request_fields=_array(_FIELD),
    fields=_array(_FIELD),
    evidence_message_ids=_REFS,
)

EXTRACTION_SCHEMA = _object(
    decisions=_array(_CLAIM),
    contracts=_array(_CONTRACT),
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
