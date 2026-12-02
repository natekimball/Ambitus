#!/bin/bash
# Local dev: web on :8000 + worker, both reading keys from ../starter/.env and settings from .env.local
set -a; source ../starter/.env; source .env.local; set +a
uv run uvicorn app.web:app --port 8000 > data-web.log 2>&1 &
WEB=$!
uv run python -m app.worker > data-worker.log 2>&1 &
WORKER=$!
echo "web pid $WEB, worker pid $WORKER"
trap 'kill $WEB $WORKER 2>/dev/null' EXIT
wait
