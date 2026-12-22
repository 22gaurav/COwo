#!/bin/sh
set -eu
if [ "${RUN_MIGRATIONS:-false}" = "true" ]; then
  alembic upgrade head
fi
# One worker on purpose: the WebSocket hub and in-process job queue live in this process's memory.
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --no-server-header --timeout-graceful-shutdown 20
