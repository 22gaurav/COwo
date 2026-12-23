"""The deterministic half of the drift engine: plain comparisons, no model, no database.

Given what main has agreed, what a branch proposes, and the security rules, it returns every problem. The
same input always gives the same findings, and each finding has a stable fingerprint.
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

FieldMap = Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class Change:
    kind: str  # added | removed | renamed | type | nullability | required | auth | contract_removed
    path: str
    expected: Any
    proposed: Any
    breaking: bool
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "expected": self.expected,
            "proposed": self.proposed,
            "breaking": self.breaking,
            "text": self.text,
        }


@dataclass(frozen=True)
class Finding:
    alert_type: str
    severity: str
    message: str
    contract_key: str | None = None
    rule_key: str | None = None
    diff: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """A different change to the same contract is a different finding, so it needs its own approval."""
        identity = [self.alert_type, self.severity, self.contract_key, self.rule_key, self.diff]
        return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        return {
            "alert_type": self.alert_type,
            "severity": self.severity,
            "contract_key": self.contract_key,
            "invariant_rule_key": self.rule_key,
            "message": self.message,
            "diff": self.diff,
        }


@dataclass(frozen=True)
class Proposed:
    contract_type: str
    contract_key: str
    action: str
    schema: dict[str, Any]


@dataclass(frozen=True)
class Rule:
    rule_key: str
    severity: str
    statement: str
    spec: dict[str, Any]


def _kind(spec: Mapping[str, Any]) -> str:
    return f"{spec['type']}<{_kind(spec['items'])}>" if spec.get("items") else str(spec["type"])


def _describe(spec: Mapping[str, Any]) -> str:
    notes = [n for n, on in (("optional", not spec["required"]), ("nullable", spec["nullable"])) if on]
    return _kind(spec) + (f" ({', '.join(notes)})" if notes else "")


def _pair_renames(removed: FieldMap, added: FieldMap) -> dict[str, str]:
    """A field that vanished next to a new one of the same shape was renamed. Pairs in a fixed order."""
    pairs: dict[str, str] = {}
    free = sorted(added)
    for name in sorted(removed):
        match = next(
            (
                n
                for n in free
                if _kind(added[n]) == _kind(removed[name])
                and added[n].get("fields") == removed[name].get("fields")
            ),
            None,
        )
        if match:
            pairs[name] = match
            free.remove(match)
    return pairs


def diff_fields(old: FieldMap, new: FieldMap, *, where: str, side: str) -> list[Change]:
    """`side` says who breaks. "output": the contract gives these fields to others, who may rely on them.
    "input": others send them, so asking for more, or refusing what was accepted, breaks them."""
    changes: list[Change] = []
    removed = {n: s for n, s in old.items() if n not in new}
    added = {n: s for n, s in new.items() if n not in old}
    renames = _pair_renames(removed, added)
    # Dropping a required field breaks people in both directions: they send it, or they read it.
    for name, spec in sorted(removed.items()):
        path = f"{where}.{name}"
        if name in renames:
            other = renames[name]
            text = f"renamed “{name}” to “{other}” in the {where}"
            changes.append(Change("renamed", path, name, other, bool(spec["required"]), text))
        else:
            text = f"removed “{name}” from the {where}"
            changes.append(Change("removed", path, _describe(spec), None, bool(spec["required"]), text))
    for name, spec in sorted(added.items()):
        if name in renames.values():
            continue
        # Existing callers do not send a field they have never heard of. A nullable column can be left out.
        optional = spec["has_default"] or (spec["nullable"] and where.startswith("table"))
        breaking = side == "input" and spec["required"] and not optional
        text = f"added {'required ' if breaking else ''}“{name}” to the {where}"
        changes.append(Change("added", f"{where}.{name}", None, _describe(spec), breaking, text))
    for name in sorted(old.keys() & new.keys()):
        before, after, path = old[name], new[name], f"{where}.{name}"
        if _kind(before) != _kind(after):
            text = f"changed the type of “{name}” in the {where} from {_kind(before)} to {_kind(after)}"
            changes.append(Change("type", path, _kind(before), _kind(after), True, text))
            continue
        if before["nullable"] != after["nullable"]:
            breaking = after["nullable"] if side == "output" else before["nullable"]
            now = "can now be null" if after["nullable"] else "can no longer be null"
            changes.append(
                Change(
                    "nullability", path, _describe(before), _describe(after), breaking,
                    f"“{name}” in the {where} {now}",
                )
            )  # fmt: skip
        if before["required"] != after["required"]:
            breaking = (
                before["required"] if side == "output" else not after["has_default"] and after["required"]
            )
            now = "is now required" if after["required"] else "may now be missing"
            changes.append(
                Change(
                    "required", path, _describe(before), _describe(after), bool(breaking),
                    f"“{name}” in the {where} {now}",
                )
            )  # fmt: skip
        nested = [(before.get("fields"), after.get("fields"), "")]
        nested.append(
            ((before.get("items") or {}).get("fields"), (after.get("items") or {}).get("fields"), "[]")
        )
        for a, b, suffix in nested:
            # No nested fields on one side means that side does not describe them, not that there are none.
            if a and b:
                changes += diff_fields(a, b, where=f"{path}{suffix}", side=side)
    return changes


def diff_contract(contract_type: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> list[Change]:
    """Every difference, breaking or not."""
    if contract_type == "api_route":
        changes = diff_fields(old["request"], new["request"], where="request", side="input")
        changes += diff_fields(old["response"], new["response"], where="response", side="output")
        before, after = old.get("auth"), new.get("auth")
        if before != after and before is not None:
            text = f"changed how callers sign in from {before} to {after or 'unspecified'}"
            changes.append(Change("auth", "auth", before, after, True, text))
        return changes
    if contract_type == "db_table":
        # A table is read and written, so both directions count.
        return _both_ways(old["columns"], new["columns"], "table")
    if contract_type == "shared_type":
        return _both_ways(old["fields"], new["fields"], "type")
    return []


def _both_ways(old: FieldMap, new: FieldMap, where: str) -> list[Change]:
    outward = diff_fields(old, new, where=where, side="output")
    inward = {(c.kind, c.path): c for c in diff_fields(old, new, where=where, side="input")}
    return [
        c if c.breaking or not inward[(c.kind, c.path)].breaking else inward[(c.kind, c.path)]
        for c in outward
    ]


def _change_type(contract_type: str) -> str:
    return "DB_SCHEMA_DRIFT" if contract_type == "db_table" else "BREAKING_API_CHANGE"


def check_change(proposal: Proposed, active: Mapping[str, Any] | None) -> list[Finding]:
    """A branch's new version of a contract against the one agreed on main."""
    if active is None:
        return []
    key = proposal.contract_key
    if proposal.action == "remove":
        kind = (
            "ENV_VAR_MISSING" if proposal.contract_type == "env_var" else _change_type(proposal.contract_type)
        )
        severity = "warning" if proposal.contract_type == "env_var" else "blocker"
        change = Change("contract_removed", key, "present", None, True, "removed the whole contract")
        return [Finding(kind, severity, f"{key}: {change.text}", key, diff=change.as_dict())]
    return [
        Finding(
            _change_type(proposal.contract_type),
            "blocker",
            f"{key}: {change.text}",
            key,
            diff=change.as_dict(),
        )
        for change in diff_contract(proposal.contract_type, active, proposal.schema)
        if change.breaking
    ]


def _missing(used: FieldMap, offered: FieldMap, where: str) -> list[Change]:
    changes = []
    for name, spec in sorted(used.items()):
        path = f"{where}.{name}"
        have = offered.get(name)
        if have is None:
            if spec["required"]:
                text = f"relies on “{name}” in the {where}, which main does not have"
                changes.append(Change("removed", path, _describe(spec), None, True, text))
        elif _kind(have) != _kind(spec):
            text = f"expects “{name}” in the {where} to be {_kind(spec)}, but on main it is {_kind(have)}"
            changes.append(Change("type", path, _kind(spec), _kind(have), True, text))
        elif spec.get("fields") and have.get("fields"):
            changes += _missing(spec["fields"], have["fields"], path)
    return changes


def check_use(proposal: Proposed, active: Mapping[str, Any] | None) -> list[Finding]:
    """What a consumer relies on against what main offers. An unknown contract is not judged."""
    if active is None or proposal.contract_type == "env_var":
        return []
    if proposal.contract_type == "api_route":
        changes = _missing(proposal.schema["request"], active["request"], "request")
        changes += _missing(proposal.schema["response"], active["response"], "response")
    else:
        part, where = ("columns", "table") if proposal.contract_type == "db_table" else ("fields", "type")
        changes = _missing(proposal.schema[part], active[part], where)
    return [
        Finding(
            _change_type(proposal.contract_type),
            "blocker",
            f"{proposal.contract_key}: this branch {change.text}",
            proposal.contract_key,
            diff=change.as_dict(),
        )
        for change in changes
    ]


def check_env(proposals: Sequence[Proposed], known: Iterable[str]) -> list[Finding]:
    """`known`: env contracts on main. Every variable a route needs must be declared somewhere."""
    removed = {p.contract_key for p in proposals if p.contract_type == "env_var" and p.action == "remove"}
    declared = {p.contract_key for p in proposals if p.contract_type == "env_var" and p.action == "define"}
    available = (set(known) - removed) | declared
    findings = []
    for proposal in proposals:
        if proposal.action == "remove":
            continue
        needed = [f"env:{name}" for name in proposal.schema.get("env", [])]
        if proposal.contract_type == "env_var" and proposal.action == "use":
            needed.append(proposal.contract_key)
        for key in needed:
            if key not in available:
                message = (
                    f"{proposal.contract_key} needs {key.removeprefix('env:')}, which nobody has declared"
                )
                diff = {"kind": "missing_env", "path": key, "expected": "declared", "proposed": None}
                diff["needed_by"] = proposal.contract_key
                findings.append(Finding("ENV_VAR_MISSING", "warning", message, key, diff=diff))
    return findings


def _field_paths(fields: FieldMap, where: str) -> Iterable[tuple[str, str]]:
    for name, spec in sorted(fields.items()):
        path = f"{where}.{name}"
        yield name, path
        if spec.get("fields"):
            yield from _field_paths(spec["fields"], path)
        if (spec.get("items") or {}).get("fields"):
            yield from _field_paths(spec["items"]["fields"], f"{path}[]")


def _normal(name: str) -> str:
    """accessToken, access-token and access_token are the same leak."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _under_prefix(path: str, prefix: str) -> bool:
    path, prefix = path.lower(), prefix.lower().rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def check_rules(proposal: Proposed, rules: Iterable[Rule]) -> list[Finding]:
    if proposal.contract_type != "api_route" or proposal.action != "define":
        return []
    key, schema, findings = proposal.contract_key, proposal.schema, []

    def violated(rule: Rule, path: str, expected: str, proposed: Any, text: str) -> None:
        diff = {"kind": rule.spec["kind"], "path": path, "expected": expected, "proposed": proposed}
        findings.append(
            Finding("SECURITY_INVARIANT_VIOLATION", rule.severity, f"{key}: {text}", key, rule.rule_key, diff)
        )

    for rule in rules:
        spec = rule.spec
        if spec["kind"] == "forbid_response_fields":
            banned = {_normal(f) for f in spec["fields"]}
            for name, path in _field_paths(schema["response"], "response"):
                if _normal(name) in banned:
                    violated(
                        rule, path, "not in the response body", name, f"“{name}” is forbidden in a response"
                    )
        elif spec["kind"] == "require_cookie_flag":
            for cookie in schema["cookies"]:
                if _normal(spec["flag"]) not in {_normal(f.split("=")[0]) for f in cookie["flags"]}:
                    text = f"cookie “{cookie['name']}” is missing the {spec['flag']} flag"
                    violated(rule, f"cookies.{cookie['name']}", spec["flag"], cookie["flags"], text)
        elif spec["kind"] == "require_auth_on_prefix":
            if _under_prefix(key.split(" ", 1)[1], spec["prefix"]) and schema.get("auth") in (None, "none"):
                text = f"routes under {spec['prefix']} must require sign-in"
                violated(rule, "auth", "session, bearer or api_key", schema.get("auth"), text)
    return findings


def path_matches(pattern: str, path: str) -> bool:
    """`**` crosses folders, `*` and `?` do not. A plain folder name covers everything inside it."""
    regex = "".join(
        ".*" if part == "**" else "[^/]*" if part == "*" else "[^/]" if part == "?" else re.escape(part)
        for part in re.split(r"(\*\*|\*|\?)", pattern.rstrip("/"))
    )
    # Ignoring case, because Login.tsx and login.tsx are one file on macOS and Windows.
    return re.fullmatch(f"{regex}(/.*)?" if "*" not in pattern else regex, path, re.IGNORECASE) is not None


TEAM_FOLDERS = ("frontend", "backend", "security", "infra")


def check_path(
    path: str, own: Sequence[str], others: Mapping[str, Sequence[str]], domain: str = "general"
) -> Finding | None:
    """`others`: owned paths of the other open branches, by team. `domain`: this branch's own team."""
    if any(path_matches(p, path) for p in own):
        return None
    # Branches of one team share its files, so another backend branch's claim does not block a backend branch.
    rivals = {team: paths for team, paths in others.items() if team != domain or domain == "general"}
    owner = next(
        (team for team, paths in sorted(rivals.items()) if any(path_matches(p, path) for p in paths)), None
    )
    folder = path.split("/")[0]
    if owner is None and domain != "general" and folder in TEAM_FOLDERS and folder != domain:
        owner = folder  # frontend/ is the frontend team's, even before a branch claims it
    if owner is None and not own:
        return None  # nobody claims this file and the branch has no fence of its own
    message = f"{path} belongs to the {owner} team" if owner else f"{path} is outside this branch's own paths"
    diff = {
        "kind": "path",
        "path": path,
        "expected": sorted(own) or "not another branch's file",
        "proposed": path,
    }
    return Finding("PATH_OWNERSHIP_OVERLAP", "blocker", message, diff={**diff, "owned_by": owner})
