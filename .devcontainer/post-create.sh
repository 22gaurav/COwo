#!/usr/bin/env bash
set -euo pipefail
python3 scripts/init_env.py

# Inside Codespaces the browser reaches the ports through *.app.github.dev, not localhost.
if [ -n "${CODESPACE_NAME:-}" ]; then
  domain="${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}"
  sed -i "s|^APP_PUBLIC_URL=.*|APP_PUBLIC_URL=https://${CODESPACE_NAME}-3000.${domain}|" .env
  sed -i "s|^NEXT_PUBLIC_API_URL=.*|NEXT_PUBLIC_API_URL=https://${CODESPACE_NAME}-8000.${domain}|" .env
fi

(cd backend && uv sync && uv run alembic upgrade head)
(cd frontend && npm ci)
