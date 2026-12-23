"""The mock agent. It reads simple commands out of the goal and the steering messages, so a demo or a test
decides exactly which contract change happens, and the same words always give the same result.

    rename "user" to "profile" in POST /api/v1/login
    add "access_token" to POST /api/v1/login        remove "access_token"
    use "user" from POST /api/v1/login              set an HttpOnly cookie on POST /api/v1/login
    write backend/login.py                          decide auth: Use session cookies
"""

import copy
import json
import re
from typing import Any

Q = r"[\"“”'`]"
_ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w\-/{}.:]*[\w}])")
_OTHER_KEY = re.compile(r"\b(table|env|type):([A-Za-z_]\w*)")
_COMMAND = re.compile(
    rf"(?i)\b(?:(?P<rename>rename)\s+{Q}(?P<old>[\w\-]+){Q}\s*(?:to|as|->|→)\s*{Q}(?P<new>[\w\-]+){Q}"
    rf"|(?P<add>add|return|include)\s+{Q}(?P<added>[\w\-]+){Q}(?:\s+as\s+(?P<type>\w+))?"
    rf"|(?P<remove>remove|drop|delete)\s+{Q}(?P<removed>[\w\-]+){Q}"
    rf"|(?P<use>use|read|expect)\s+{Q}(?P<used>[\w\-]+){Q}"
    r"|(?P<cookie>set)\s+an?\s+(?P<flag>\w+)\s+cookie"
    r"|(?P<write>write|create|edit)\s+(?P<path>[\w\-./]+\.\w+)"
    r"|(?P<decide>decide)\s+(?P<topic>[\w\-]+):\s*(?P<statement>[^.\n]+))"
)
_TYPES = {"api_route": "", "table": "db_table", "env": "env_var", "type": "shared_type"}
_STRING = {"type": "string", "required": True, "nullable": False, "has_default": False}


def _keys(text: str) -> list[tuple[int, str, str]]:
    found = [(m.start(), "api_route", f"{m[1]} {m[2]}") for m in _ROUTE.finditer(text)]
    found += [(m.start(), _TYPES[m[1]], m[0]) for m in _OTHER_KEY.finditer(text)]
    return sorted(found)


def _part(kind: str) -> str:
    return {"api_route": "response", "db_table": "columns", "shared_type": "fields"}[kind]


def _empty(kind: str) -> dict[str, Any]:
    if kind == "api_route":
        return {
            "request": {},
            "response": {},
            "auth": "session",
            "cookies": [],
            "status_codes": [200],
            "env": [],
        }
    return {} if kind == "env_var" else {_part(kind): {}}


def work_on(payload: dict[str, Any]) -> dict[str, Any]:
    """Applies the commands to the contracts as this branch sees them."""
    known = {c["contract_key"]: c for c in payload["contracts"]}
    touched: dict[str, dict[str, Any]] = {}
    files, decisions = [], []
    default = next(iter(sorted(payload["proposed_keys"])), None)
    for text in payload["instructions"]:
        keys = _keys(text)
        commands = list(_COMMAND.finditer(text))
        for command in commands:
            if command["write"]:
                files.append(
                    {
                        "path": command["path"],
                        "content": f"# {command['path']}\n# Drafted by the mock agent\n",
                    }
                )
                continue
            if command["decide"]:
                decisions.append({"topic_key": command["topic"], "statement": command["statement"].strip()})
                continue
            # The contract named right after the command, or else the last one named before it.
            after = next((k for k in keys if k[0] >= command.end()), None)
            before = next((k for k in reversed(keys) if k[0] < command.start()), None)
            target = after or before
            if target:
                kind, key = target[1], target[2]
            elif default:
                kind, key = known[default]["contract_type"], default
            else:
                continue
            action = "use" if command["use"] else "define"
            if key not in touched or touched[key]["action"] != action:
                base = known[key]["schema_json"] if key in known and action == "define" else _empty(kind)
                touched[key] = {"contract_type": kind, "contract_key": key, "action": action}
                touched[key]["schema_json"] = copy.deepcopy(base)
            schema = touched[key]["schema_json"]
            if command["cookie"]:
                name = next((c["name"] for c in schema["cookies"]), "session")
                schema["cookies"] = [{"name": name, "flags": sorted({command["flag"], "Secure"})}]
            elif kind != "env_var":
                fields = schema[_part(kind)]
                if command["rename"] and command["old"] in fields:
                    fields[command["new"]] = fields.pop(command["old"])
                elif command["add"]:
                    fields[command["added"]] = {**_STRING, "type": (command["type"] or "string").lower()}
                elif command["remove"]:
                    fields.pop(command["removed"], None)
                elif command["use"]:
                    offered = known.get(key, {}).get("schema_json", {}).get(_part(kind), {})
                    fields[command["used"]] = copy.deepcopy(offered.get(command["used"], _STRING))
        if all(c["write"] or c["decide"] for c in commands):
            # “Build POST /api/v1/logout” defines a route nobody has described yet.
            for _, kind, key in keys:
                if key not in known and key not in touched:
                    schema = _empty(kind)
                    if kind == "api_route":
                        schema["response"] = {"ok": {**_STRING, "type": "boolean"}}
                    touched[key] = {"contract_type": kind, "contract_key": key, "action": "define"}
                    touched[key]["schema_json"] = schema
    return {
        "contracts": [touched[k] for k in sorted(touched)],
        "files": files,
        "decisions": decisions,
        "done": True,
    }


def agent_reply(payload: dict[str, Any]) -> str:
    kind = payload["step"]
    steers = [s for s in payload["steers"]]
    heard = "".join(f"\nFollowing {s['author']}'s instruction #{s['seq']}: {s['content']}" for s in steers)
    if kind == "plan":
        keys = sorted({k for text in payload["instructions"] for _, _, k in _keys(text)})
        about = f"2. Work on {', '.join(keys)}." if keys else "2. Do the work the goal describes."
        return (
            f"1. Read the contracts and security rules on main.\n{about}\n"
            f"3. Check the result against main before anyone merges it.\n"
            f"This is a simulated plan, so no model was called.{heard}"
        )
    if kind == "summary":
        keys = ", ".join(sorted(payload["proposed_keys"])) or "none"
        return (
            f"Finished: {payload['goal']}\nContracts touched: {keys}.\n"
            f"This is a simulated summary, so no model was called.{heard}"
        )
    work = work_on(payload)
    names = ", ".join(c["contract_key"] for c in work["contracts"]) or "no contracts"
    return (
        f"Simulated work on {names}.{heard}\n\n```cowo\n"
        f"{json.dumps(work, sort_keys=True, ensure_ascii=False)}\n```"
    )
