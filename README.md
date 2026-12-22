# COwo

A shared workspace where a team talks to AI the way it works on code. `main` is one thread everyone sees. Anyone can
fork a branch from any message, explore an idea, and open a merge request. COwo summarises the branch, checks it
against the decisions the team already made, and merges the outcome back into `main`.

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

## Try the main flow

1. As Alice, send a message on `main`, then choose **Fork from here**.
2. On the branch, write `Decision (database): Use Postgres`. The simulated checker reads lines in that form.
3. Choose **Open Merge Request**, then **Approve Merge**. The decision appears beside `main`.
4. As Bob, fork `main`, write `Decision (database): Use SQLite` and open a merge request. It shows a contradiction that
   Alice must settle before it can merge.

## Real AI replies

Set these in `.env`, then restart.

| Option | Settings | Cost |
|---|---|---|
| Simulated (default) | `LLM_PROVIDER=mock` | Free |
| Free tiers | `LLM_PROVIDER=free_chain` and one or more of `GEMINI_API_KEY` ([get one](https://aistudio.google.com/apikey)), `GROQ_API_KEY` ([get one](https://console.groq.com/keys)), `OPENROUTER_API_KEY` ([get one](https://openrouter.ai/settings/keys)) | Free, with daily limits |
| Your own keys | Choose a key mode under **Usage** in the app, then paste an OpenAI, Anthropic or Gemini key | Billed by that provider |

Do not put confidential text through the free tiers. Google uses
[free-tier content to improve its products](https://ai.google.dev/gemini-api/docs/pricing). The app shows a warning
while this mode is on, and `DEMO_DAILY_TURN_CAP` limits each workspace to 40 turns a day.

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
3. Set `DEV_AUTH_BYPASS=false`, `CLERK_ENABLED=true`, `CLERK_ISSUER=https://<your-app>.clerk.accounts.dev`,
   `CLERK_JWKS_URL=<issuer>/.well-known/jwks.json` and `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`, then rebuild.

## Put it on Azure for Students

[Azure for Students](https://azure.microsoft.com/en-us/free/students/) gives $100 of credit without a card. Set up Clerk
first.

1. Push this repository to GitHub, run the **Publish backend image** workflow, and make the resulting package public.
2. Run:
   ```bash
   az login
   export IMAGE=ghcr.io/<you>/cowo-backend:latest
   export CLERK_JWKS_URL=... CLERK_ISSUER=... NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=...
   infra/azure_deploy.sh up
   ```
   If Azure refuses the region, set `LOCATION` to one your subscription allows.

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
backend/app/
  api/                 routes and the WebSocket
  core/                settings, sign-in, roles, key vault, secret scrubbing
  models/              tables; migrations are in backend/alembic
  services/
    chat.py            one turn: reserve budget, stream, settle
    dag/               branches, history, compaction
    billing/           pool, reservations, which key pays
    llm_router/        provider adapters, model catalog, free-tier limits
    merge/             extraction, conflict check, commit, revert, sync
    realtime/          live events
  workers/             in-process job queue and expired-reservation cleanup
frontend/src/          Next.js app, exported as static files
infra/                 optional Azure script
```

- **A branch is a pointer.** Forking inserts one row and copies no messages.
- **Budgets reserve before they spend.** Each turn holds its highest possible cost, then settles the real one, so
  simultaneous turns cannot overspend the pool. A database constraint backs this up.
- **Merges are optimistic.** If `main` moved after the check, approval is refused until the check runs again.
- **Private means private.** Only the owner can see a private branch. Admins cannot either.
- **Keys stay sealed.** Provider keys use AES-256-GCM, are decrypted for one request at a time, and go only to the
  providers' official addresses.

### Rotating the vault key

Move the current value into `KEY_VAULT_PREVIOUS_KEYS` as `1:<old key>`, put a new 32-byte base64 key in
`KEY_VAULT_MASTER_KEY`, and raise `KEY_VAULT_KEY_VERSION`. Keep the old entry until everyone has replaced their key.

## Limits to know about

- **One server process.** Live events, running replies and jobs live in memory, so run a single replica. Scaling out
  means replacing `services/realtime/hub.py`, `workers/queue.py` and the reply registry in `services/chat.py`.
- **One reply at a time per branch.** Teammates fork, or wait a few seconds.
- **Branches merge into `main` only**, not into each other.
- **Invites send no email.** People get access when they sign in with the invited address.
- **On Azure, a reply longer than about four minutes is cut off** by the Container Apps request limit.
