"""What each kind of step asks the model to do."""

INSTRUCTIONS = {
    "plan": """Plan the work for the goal in <goal>. Answer in at most six short numbered lines. Name the API \
routes, database tables, environment variables and files you expect to touch, and which security invariants apply. \
Do not write the solution yet.""",
    "execute": """Carry out the next part of the plan. Explain what you did in a few sentences, then end with \
exactly one fenced block, so the server can check your work before anyone merges it:

```cowo
{"contracts": [{"contract_type": "api_route", "contract_key": "POST /api/v1/example", "action": "define", \
"schema_json": {"request": {"email": "string"}, "response": {"id": "string", "nickname": "string?"}, \
"auth": "session", "cookies": [{"name": "sid", "flags": ["HttpOnly", "Secure"]}], "status_codes": [200, 401], \
"env": ["EXAMPLE_KEY"]}}], "files": [{"path": "backend/example.py", "content": "..."}], \
"decisions": [{"topic_key": "auth", "statement": "..."}], "done": true}
```

Rules for the block:
- contracts: every contract you add or change, complete and not only the difference. action is "define", "remove", \
or "use" for a contract of another team that this work relies on (then list only the fields you read or send).
- contract_type is api_route, db_table (schema_json {"columns": {...}}, key "table:users"), env_var \
({"required": true, "secret": true}, key "env:NAME", never a value) or shared_type ({"fields": {...}}, key "type:Name").
- A trailing "?" on a type means the field may be missing.
- files: drafts of new files, short ones only. Use an empty list when there are none.
- done: false only if another round of work is needed.""",
    "summary": """The work is finished and checked. Write a handover note for the team in at most eight lines: what \
was done, which contracts changed, what is still open, and what each other team has to do. State each settled \
decision in one clear sentence.""",
}
