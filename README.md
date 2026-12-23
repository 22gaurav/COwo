# COwo

A shared workspace where an engineering team runs AI agents together. Everyone can watch a run live, pause it, redirect
it, or hand it to a teammate. Each piece of work happens on a branch. `main` keeps the team's agreed API routes, tables,
environment variables, decisions and security rules, and every branch is checked against them while it is still in
progress.

It runs at ₹0 with no card: replies are simulated until you add a free or private AI key.

## Start it

You need Docker and Python 3.

```bash
python3 scripts/init_env.py        # creates .env with random local secrets
docker compose up --build
```

Open <http://localhost:3000> and choose Alice (owner), Bob or Priya (editors) or Sam (viewer). Open a second tab as
someone else to see changes arrive live.

**GitHub Codespaces:** create a codespace, then run the two commands under "Without Docker" in two terminals. Setup
runs by itself. In the Ports tab, set port 8000 to **Public**, or the browser cannot reach the API. The demo sign-in has
no passwords, so set it back to Private when you finish.

**Without Docker** (needs Python 3.12, [uv](https://docs.astral.sh/uv/), Node 20.12+ and Postgres 16 with a `cowo` user
and database):

```bash
cd backend && uv sync && uv run alembic upgrade head && uv run uvicorn app.main:app --reload
cd frontend && npm ci && npm run dev
```

## Test it

```bash
createdb -U cowo cowo_test         # once; tests wipe this database
cd backend && uv run ruff check . && uv run ruff format --check . && uv run pytest
cd frontend && npm run lint && npm run typecheck && npm run build
```

With only Docker, create the test database with `docker compose exec db createdb -U cowo cowo_test`. The backend tests
use a real Postgres and a real server, because most of what they check is locking and streaming.

## Try the login demo

Open two or three windows side by side, each as a different person.

1. As Alice, choose **Load Login Drift Demo**. It creates Frontend, Backend and Security branches, and Bob's agent starts
   changing `POST /api/v1/login`.
2. The agent renames `user` to `profile` and returns `access_token`. The run stops at the approval gate with two alerts:
   the rename breaks the Frontend branch, and the token breaks a security rule.
3. As Bob, choose **Hand off** and pick the Security team. As Priya, choose **Take the Wheel**.
4. In the steer box, send `Rename "profile" to "user" in POST /api/v1/login`, then
   `Remove "access_token" from POST /api/v1/login`. Bob can send one of them. The agent follows them in order.
5. The alerts clear and the run finishes. As Bob, open **Merge / PR** and choose **Open Merge Request**. As Alice, choose
   **Approve Merge**.

If a blocking alert is still open, the merge stays blocked until it is fixed, or until an owner, an admin or someone on
the Security team overrides it with a reason.

To write your own, start a run with a goal such as `Add GET /api/v1/profile and write backend/profile.py`. In a chat turn,
the simulated checker reads lines like `Decision (database): Use Postgres` and
`Contract (GET /api/v1/profile): name:string, email?:string`. These forms are only needed while replies are simulated.

## Check contracts from your editor or CI

Under **Team**, an owner or admin can create a token. With it, tools such as Claude Code, Cursor or Codex can read
`main`'s contracts and security rules and test a change against them. No model is called and nothing is saved.

```bash
curl -H "Authorization: Bearer $COWO_TOKEN" http://localhost:8000/api/v1/integrations/mcp/context
curl -H "Authorization: Bearer $COWO_TOKEN" -H "Content-Type: application/json" \
  -d '{"contracts":[{"contract_type":"api_route","contract_key":"POST /api/v1/login","schema_json":{"response":{"profile":{"type":"object","required":true}}}}]}' \
  http://localhost:8000/api/v1/integrations/mcp/check-contract
```

These are plain HTTP endpoints for a future MCP server to call, not an MCP server. `/integrations/github/webhook` is also a
stub: it returns the comment it would post, and posts nothing.

## Real AI replies

Set these in `.env`, then restart.

| Option | Settings | Cost |
|---|---|---|
| Simulated (default) | `LLM_PROVIDER=mock` | Free |
| Free tiers | `LLM_PROVIDER=free_chain` and one or more of `GEMINI_API_KEY` ([get one](https://aistudio.google.com/apikey)), `GROQ_API_KEY` ([get one](https://console.groq.com/keys)), `OPENROUTER_API_KEY` ([get one](https://openrouter.ai/settings/keys)) | Free, with daily limits |
| Your own keys | Choose a key mode under **Usage** in the app, then paste an OpenAI, Anthropic or Gemini key | Billed by that provider |

Do not put confidential text through the free tiers. Google uses
[free-tier content to improve its products](https://ai.google.dev/gemini-api/docs/pricing). The app shows a warning
while this mode is on, and `DEMO_DAILY_TURN_CAP` limits each workspace to 40 turns or agent steps a day.

ChatGPT Plus and Claude Pro subscriptions do not include API access, and COwo does not work around that.

Model names and prices change. Add or correct them with `MODEL_CATALOG_OVERRIDES`; the format is in
`backend/app/services/llm_router/catalog.py`.

### Credits

Payments are not connected. A workspace starts with a $5 simulated pool. To add more, open **Usage**, then **Add test
credits**, and enter `ADMIN_API_SECRET` from `.env`.

## Real sign-in with Clerk

The password-free sign-in only works with `ENV=local`; the server refuses to start with it anywhere else.

1. Create a free [Clerk](https://clerk.com) application.
2. Under **Sessions**, customise the session token and add:
   ```json
   { "email": "{{user.primary_email_address}}", "email_verified": "{{user.email_verified}}", "name": "{{user.full_name}}" }
   ```
3. Copy the publishable key from Clerk's **API keys** page and run
   `python3 scripts/setup_clerk.py pk_test_...`, then `docker compose up --build`. The secret key is not needed.

`python3 scripts/setup_clerk.py --off` brings the demo people back.

## Put it on Azure for Students

[Azure for Students](https://azure.microsoft.com/en-us/free/students/) gives $100 of credit without a card. Set up Clerk
first.

1. Push this repository to GitHub, run the **Publish backend image** workflow, and make the resulting package public.
2. Run:
   ```bash
   az login
   export IMAGE=ghcr.io/<you>/cowo-backend:latest
   export NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_...
   infra/azure_deploy.sh regions                   # then pick from this list:
   export LOCATION=... SWA_LOCATION=...
   infra/azure_deploy.sh up
   ```
   The script asks before it creates anything.

The script creates a B1MS Postgres server, one Container App that scales to zero, and a free Static Web App, all on
default Azure HTTPS addresses. It writes generated secrets to `.azure.env`. Back that file up: without it, saved API keys
cannot be decrypted.

**Keep the credit from draining**

- Run `infra/azure_deploy.sh stop` after each demo and `start` before the next one. Azure
  [restarts a stopped server after 7 days](https://learn.microsoft.com/azure/postgresql/flexible-server/concepts-limits),
  so stop it again if you are not using it. Storage is still charged while it is stopped.
- In the portal, open **Cost Management**, then **Budgets**, and add a $5 monthly budget with email alerts at 50% and
  90%. A budget only sends alerts; it does not stop anything.
- `infra/azure_deploy.sh delete` removes everything, including the data.

## How it is laid out

```
backend/
  alembic/             database migrations
  app/
    api/               routes and the WebSocket
    core/              settings, sign-in, roles, key vault, secret scrubbing
    models/            tables
    seeds/             demo people and the login demo
    services/
      agent_runner/    live runs: steps, steering, pause, hand-off, restart recovery
      contracts/       drift checks, alerts, the ledger, file ownership
      billing/         pool, reservations, which key pays
      dag/             branches, history, compaction
      integrations/    tokens for outside tools
      llm_router/      provider adapters, prompt order, model catalog, free-tier limits
      merge/           extraction, conflict check, commit, revert, sync
      realtime/        live events
    workers/           in-process job queue and expired-reservation cleanup
    tests/
frontend/src/
  app/                 the page (exported as static files)
  components/          sidebar, session, contracts_drawer, merge_drawer, billing, onboarding, settings
  hooks/  lib/
infra/                 optional Azure script
.devcontainer/  .github/workflows/  docker-compose.yml
```

- **A run is saved after every step.** A restart loses at most the step in progress, and the run waits to be resumed. Whoever holds the wheel pays for the
  next step.
- **Drift checks use rules, not a model.** Contracts and security rules are compared field by field, so the same change
  always gives the same answer. A model is only asked about conflicts between written decisions.
- **A branch is a pointer.** Forking inserts one row and copies no messages.
- **Budgets reserve before they spend.** Each step holds its highest possible cost, then settles the real one, so
  simultaneous steps cannot overspend the pool. If the pool runs out, the run pauses. A database constraint backs this up.
- **Merges are optimistic.** If `main` moved after the check, approval is refused until the check runs again.
- **Branches are shared by default, and private means private.** Only the owner can see a private branch. Admins cannot
  either.
- **Keys stay sealed.** Provider keys use AES-256-GCM, are decrypted for one request at a time, and go only to the
  providers' official addresses.

### Rotating the vault key

Move the current value into `KEY_VAULT_PREVIOUS_KEYS` as `1:<old key>`, put a new 32-byte base64 key in
`KEY_VAULT_MASTER_KEY`, and raise `KEY_VAULT_KEY_VERSION`. Keep the old entry until everyone has replaced their key.

## Limits to know about

- **One server process.** Live events, running replies and jobs live in memory, so run a single replica. Scaling out
  means replacing `services/realtime/hub.py`, `workers/queue.py` and the reply registry in `services/chat.py`.
- **One reply or agent run at a time per branch.** Teammates steer the run, or fork.
- **Agents draft, they do not deploy.** Files an agent writes are stored in COwo. It does not run code or push to GitHub.
- **Branches merge into `main` only**, not into each other.
- **Invites send no email.** People get access when they sign in with the invited address.
- **On Azure, a chat reply longer than about four minutes is cut off** by the Container Apps request limit. An agent run
  continues while someone has the app open. If everyone leaves, Azure may shut the server down, and the run
  waits as paused, with its finished steps kept, until someone chooses **Resume**.
