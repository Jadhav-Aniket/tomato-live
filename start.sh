#!/bin/sh
# One image, three roles: `web` (API + SSE), `worker` (dispatch + sweeper), or `all` (both in one container).
set -e

web() {
  exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_CONCURRENCY:-2}" \
    --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 10
}

case "${1:-all}" in
  worker) exec python -m app.dispatch.worker ;;
  web) alembic upgrade head; web ;;
  all)
    alembic upgrade head
    python -m app.dispatch.worker & worker=$!
    web & web=$!
    trap 'kill $worker $web 2>/dev/null; wait; exit 0' TERM INT
    # If either process dies, stop the container so the platform restarts both.
    while kill -0 $worker 2>/dev/null && kill -0 $web 2>/dev/null; do sleep 1; done
    kill $worker $web 2>/dev/null || true
    exit 1 ;;
  *) echo "unknown role: $1" >&2; exit 2 ;;
esac
