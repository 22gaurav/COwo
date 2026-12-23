"""The shape of a contract. Anything a model, a teammate or an external agent proposes is parsed by these
models first, so the validator only ever sees well-formed, canonical data."""

import json
import re
import warnings
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

# `schema_json` is the column and API name. It hides a method Pydantic deprecated years ago.
warnings.filterwarnings("ignore", message='Field name "schema_json"')

ContractType = Literal["api_route", "db_table", "env_var", "shared_type"]
Action = Literal["define", "use", "remove"]
MAX_SCHEMA_CHARS = 20_000
MAX_DEPTH = 8

_ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/\S*)$", re.IGNORECASE)
_NAME = re.compile(r"^[A-Za-z_][\w.\-]*$")
_PREFIX = {"db_table": "table:", "env_var": "env:", "shared_type": "type:"}


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _shorthand(value: Any) -> Any:
    """`"string"` means a required string. `"string?"` means it may be missing."""
    if isinstance(value, str):
        return {"type": value.removesuffix("?"), "required": not value.endswith("?")}
    return value


class FieldSpec(Shape):
    type: Annotated[str, Field(min_length=1, max_length=80), AfterValidator(lambda t: t.strip().lower())]
    required: bool = True
    nullable: bool = False
    has_default: bool = False
    fields: "Fields | None" = None  # when type is "object"
    items: "Annotated[FieldSpec, BeforeValidator(_shorthand)] | None" = None  # when type is "array"


FieldName = Annotated[str, Field(min_length=1, max_length=120)]
Fields = Annotated[dict[FieldName, Annotated[FieldSpec, BeforeValidator(_shorthand)]], Field(max_length=200)]
EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,119}$")]


class Cookie(Shape):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    flags: Annotated[list[Annotated[str, Field(max_length=40)]], Field(max_length=10)] = []


class ApiRoute(Shape):
    request: Fields = {}
    response: Fields = {}
    # None means the proposal does not say, which is not the same as "none" (public on purpose).
    auth: Literal["none", "session", "bearer", "api_key"] | None = None
    cookies: Annotated[list[Cookie], Field(max_length=20)] = []
    status_codes: Annotated[list[Annotated[int, Field(ge=100, le=599)]], Field(max_length=30)] = []
    env: Annotated[list[EnvName], Field(max_length=50)] = []


class DbTable(Shape):
    columns: Fields = {}


class SharedType(Shape):
    fields: Fields = {}


class EnvVar(Shape):
    """Names and purpose only. There is no field for a value, so a secret cannot be stored here."""

    required: bool = True
    secret: bool = False
    description: Annotated[str, Field(max_length=300)] = ""


SCHEMAS: dict[str, type[Shape]] = {
    "api_route": ApiRoute,
    "db_table": DbTable,
    "env_var": EnvVar,
    "shared_type": SharedType,
}
FieldSpec.model_rebuild()


def canonical_key(contract_type: str, key: str) -> str:
    key = " ".join(key.split())
    if contract_type == "api_route":
        match = _ROUTE.match(key)
        if match is None:
            raise ValueError("An API route is named like POST /api/v1/login")
        path = match.group(2).split("?")[0].rstrip("/") or "/"
        return f"{match.group(1).upper()} {path}"
    prefix = _PREFIX[contract_type]
    name = key.removeprefix(prefix).strip()
    if not _NAME.match(name):
        raise ValueError(f"This contract is named like {prefix}example")
    return prefix + name


def _depth(value: Any) -> int:
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return 1 + max((_depth(v) for v in children), default=0)


def clean_schema(contract_type: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Validated and in one canonical form, so equal contracts are equal JSON."""
    if len(json.dumps(schema, default=str)) > MAX_SCHEMA_CHARS:
        raise ValueError("This contract is too large")
    if _depth(schema) > MAX_DEPTH * 2 + 2:
        raise ValueError("This contract is nested too deeply")
    parsed = SCHEMAS[contract_type].model_validate(schema)
    clean = parsed.model_dump(exclude_none=True)
    for name in ("env", "status_codes"):
        if name in clean:
            clean[name] = sorted(set(clean[name]))
    return clean


class Proposal(Shape):
    """One contract that a branch defines, relies on, or removes."""

    contract_type: ContractType
    contract_key: Annotated[str, Field(min_length=1, max_length=300)]
    action: Action = "define"
    # For `use`: only the parts that are read or sent.
    schema_json: dict[str, Any] = {}

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        self.contract_key = canonical_key(self.contract_type, self.contract_key)
        self.schema_json = (
            {} if self.action == "remove" else clean_schema(self.contract_type, self.schema_json)
        )
        return self


class ForbidResponseFields(Shape):
    kind: Literal["forbid_response_fields"]
    fields: Annotated[list[FieldName], Field(min_length=1, max_length=50)]
    applies_to: Literal["api_route"] = "api_route"


class RequireCookieFlag(Shape):
    kind: Literal["require_cookie_flag"]
    flag: Annotated[str, Field(min_length=1, max_length=40)]


class RequireAuthOnPrefix(Shape):
    kind: Literal["require_auth_on_prefix"]
    prefix: Annotated[str, Field(pattern=r"^/\S*$", max_length=300)]


RuleSpec = Annotated[
    ForbidResponseFields | RequireCookieFlag | RequireAuthOnPrefix, Field(discriminator="kind")
]
