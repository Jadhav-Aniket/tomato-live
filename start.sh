#!/bin/sh
# One image, two processes: `start.sh web` (API + SSE) and `start.sh worker` (dispatch + sweeper).
# On Railway the role comes from PROCESS_TYPE, so both services can share one config.
set -e
role="${PROCESS_TYPE:-${1:-web}}"
if [ "$role" = "worker" ]; then
  exec python -m app.dispatch.worker
fi
alembic upgrade head
exec uvicorn app.main:app --host "${BIND_HOST:-0.0.0.0}" --port "${PORT:-8000}" \
  --workers "${WEB_CONCURRENCY:-2}" --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 10
