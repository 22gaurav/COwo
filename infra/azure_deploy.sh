#!/usr/bin/env bash
# Optional: run COwo on an Azure for Students subscription. Default HTTPS addresses, no custom domain.
#
#   infra/azure_deploy.sh regions  show which regions your subscription allows
#   infra/azure_deploy.sh up       create or update everything
#   infra/azure_deploy.sh stop     stop Postgres after a demo
#   infra/azure_deploy.sh start    start Postgres before a demo
#   infra/azure_deploy.sh delete   delete the whole resource group
#
# Needs: az (signed in with `az login`), node 20+, python3. Settings come from the environment:
#   IMAGE                              public backend image, e.g. ghcr.io/<you>/cowo-backend:latest
#   NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY  from Clerk's API keys page
#   LLM_PROVIDER=mock|free_chain, GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY   (optional)
#   LOCATION, SWA_LOCATION, RESOURCE_GROUP                                           (optional)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATE="$ROOT/.azure.env" # generated names and secrets, so `up` can run again; ignored by git
GROUP="${RESOURCE_GROUP:-cowo-demo}"
LOCATION="${LOCATION:-centralindia}"
SWA_LOCATION="${SWA_LOCATION:-eastasia}" # Static Web Apps exists in fewer regions
export AZURE_CORE_ONLY_SHOW_ERRORS=true

say() { printf '\n==> %s\n' "$*"; }
need() { [ -n "${!1:-}" ] || { echo "Set $1 first. See the top of this file." >&2; exit 2; }; }
confirm() { read -r -p "$1 Type yes to continue: " answer; [ "$answer" = yes ] || { echo "Nothing was changed."; exit 1; }; }
exists() { "$@" --output none 2>/dev/null; }

load_state() {
  if [ ! -f "$STATE" ]; then
    (
      umask 077
      python3 - >"$STATE" <<'PY'
import base64, secrets
print(f"SUFFIX={secrets.token_hex(3)}")
print(f"DB_PASSWORD=Pg1-{secrets.token_hex(20)}")
print(f"ADMIN_API_SECRET={secrets.token_urlsafe(32)}")
print(f"KEY_VAULT_MASTER_KEY={base64.b64encode(secrets.token_bytes(32)).decode()}")
PY
    )
    echo "Wrote $STATE. Back it up: without it, saved API keys cannot be decrypted."
  fi
  # shellcheck disable=SC1090
  . "$STATE"
  DB="cowo-db-$SUFFIX" API="cowo-api-$SUFFIX" WEB="cowo-web-$SUFFIX" ENVIRONMENT="cowo-env"
}

up() {
  need IMAGE; need NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY
  local clerk
  clerk="$(python3 "$ROOT/scripts/setup_clerk.py" --print "$NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY")"
  CLERK_ISSUER="$(sed -n 's/^CLERK_ISSUER=//p' <<<"$clerk")"
  CLERK_JWKS_URL="$(sed -n 's/^CLERK_JWKS_URL=//p' <<<"$clerk")"
  echo "Subscription: $(az account show --query name -o tsv)"
  echo "Creates in '$GROUP' ($LOCATION): PostgreSQL B1MS with 32 GB, one Container App (0 to 1 replicas), one free Static Web App."
  confirm "These use your student credit once the free allowances run out."
  load_state
  for provider in Microsoft.App Microsoft.DBforPostgreSQL Microsoft.Web; do
    az provider register --namespace "$provider" --wait
  done
  az group create -n "$GROUP" -l "$LOCATION" -o none

  say "Website address"
  exists az staticwebapp show -g "$GROUP" -n "$WEB" ||
    az staticwebapp create -g "$GROUP" -n "$WEB" -l "$SWA_LOCATION" --sku Free -o none
  local web_url api_url
  web_url="https://$(az staticwebapp show -g "$GROUP" -n "$WEB" --query defaultHostname -o tsv)"

  say "Postgres (this takes a few minutes the first time)"
  # 0.0.0.0 admits Azure services only. TLS and a random password still apply.
  exists az postgres flexible-server show -g "$GROUP" -n "$DB" ||
    az postgres flexible-server create -g "$GROUP" -n "$DB" -l "$LOCATION" --version 16 \
      --tier Burstable --sku-name Standard_B1ms --storage-size 32 --storage-auto-grow Disabled \
      --backup-retention 7 --admin-user cowo --admin-password "$DB_PASSWORD" \
      --public-access 0.0.0.0 --yes -o none
  exists az postgres flexible-server db show -g "$GROUP" -s "$DB" -n cowo ||
    az postgres flexible-server db create -g "$GROUP" -s "$DB" -n cowo -o none

  say "API"
  exists az containerapp env show -g "$GROUP" -n "$ENVIRONMENT" ||
    az containerapp env create -g "$GROUP" -n "$ENVIRONMENT" -l "$LOCATION" --logs-destination none -o none

  local secrets=(
    "database-url=postgresql+asyncpg://cowo:$DB_PASSWORD@$DB.postgres.database.azure.com:5432/cowo?sslmode=require"
    "admin-secret=$ADMIN_API_SECRET"
    "vault-key=$KEY_VAULT_MASTER_KEY"
  )
  local vars=(
    ENV=production DEPLOY_TARGET=azure RUN_MIGRATIONS=true DEV_AUTH_BYPASS=false BILLING_ADAPTER=mock_admin
    "APP_PUBLIC_URL=$web_url" "ALLOWED_CORS_ORIGINS=$web_url"
    CLERK_ENABLED=true "CLERK_JWKS_URL=$CLERK_JWKS_URL" "CLERK_ISSUER=$CLERK_ISSUER"
    "LLM_PROVIDER=${LLM_PROVIDER:-mock}" DB_POOL_SIZE=5 DB_MAX_OVERFLOW=10
    DATABASE_URL=secretref:database-url ADMIN_API_SECRET=secretref:admin-secret
    KEY_VAULT_MASTER_KEY=secretref:vault-key
  )
  local name
  for name in GEMINI_API_KEY GROQ_API_KEY OPENROUTER_API_KEY; do
    [ -n "${!name:-}" ] || continue
    local secret; secret="$(tr 'A-Z_' 'a-z-' <<<"$name")"
    secrets+=("$secret=${!name}")
    vars+=("$name=secretref:$secret")
  done

  # Never more than one replica: live events and running replies are kept in that process's memory.
  if exists az containerapp show -g "$GROUP" -n "$API"; then
    az containerapp secret set -g "$GROUP" -n "$API" --secrets "${secrets[@]}" -o none
    # A new revision name makes Azure pull the image again and pick up changed secrets.
    az containerapp update -g "$GROUP" -n "$API" --image "$IMAGE" --set-env-vars "${vars[@]}" \
      --min-replicas 0 --max-replicas 1 --revision-suffix "r$(date +%s)" -o none
  else
    az containerapp create -g "$GROUP" -n "$API" --environment "$ENVIRONMENT" --image "$IMAGE" \
      --cpu 0.25 --memory 0.5Gi --min-replicas 0 --max-replicas 1 \
      --ingress external --target-port 8000 --secrets "${secrets[@]}" --env-vars "${vars[@]}" -o none
  fi
  api_url="https://$(az containerapp show -g "$GROUP" -n "$API" --query properties.configuration.ingress.fqdn -o tsv)"

  say "Website"
  (
    cd "$ROOT/frontend"
    npm ci --no-audit --no-fund
    NEXT_PUBLIC_API_URL="$api_url" npm run build
    SWA_CLI_DEPLOYMENT_TOKEN="$(az staticwebapp secrets list -g "$GROUP" -n "$WEB" --query properties.apiKey -o tsv)" \
      npx --yes @azure/static-web-apps-cli@2 deploy ./out --env production
  )

  say "Waiting for the API"
  curl --fail --silent --show-error --retry 20 --retry-delay 6 --retry-all-errors "$api_url/readyz"
  printf '\n\nApp: %s\nAPI: %s\n' "$web_url" "$api_url"
  echo "After the demo, run: infra/azure_deploy.sh stop"
}

# Student subscriptions may only use a few regions, and the list differs from person to person.
regions() {
  local found region
  found="$(az policy assignment list -o tsv --query "[].parameters.[listOfAllowedLocations.value, allowedLocations.value][][]")"
  if [ -z "$found" ]; then
    echo "No region limit found. On a new subscription it can take a day or two to appear."
    return
  fi
  for region in $found; do
    case "$region" in
      westus2 | centralus | eastus2 | westeurope | eastasia) echo "$region (also works for SWA_LOCATION)" ;;
      *) echo "$region" ;;
    esac
  done
}

case "${1:-}" in
  regions) regions ;;
  up) up ;;
  stop | start)
    load_state
    az postgres flexible-server "$1" -g "$GROUP" -n "$DB" -o none
    echo "Postgres: $1 done."
    [ "$1" = start ] || echo "Azure starts a stopped server again by itself after 7 days."
    ;;
  delete)
    confirm "This permanently deletes resource group '$GROUP' with its database and all conversations."
    az group delete -n "$GROUP" --yes
    ;;
  *) sed -n '2,15p' "$0"; exit 2 ;;
esac
