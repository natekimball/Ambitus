#!/bin/bash
# Container entrypoint: runs the web server and a worker that restarts itself if it dies, and forwards shutdown
# signals so that, on deploy or stop, the worker can release its runs cleanly (requeue + delete sandboxes).
set -u
uvicorn app.web:app --host 0.0.0.0 --port 8080 --proxy-headers --forwarded-allow-ips='*' &
WEB=$!
STOP=0
WORKER=
trap 'STOP=1; kill -TERM $WEB $WORKER 2>/dev/null' TERM INT
while [ "$STOP" -eq 0 ]; do
  python -m app.worker &
  WORKER=$!
  wait "$WORKER"            # returns early if a signal arrives; the trap has already forwarded it
  code=$?
  [ "$STOP" -eq 1 ] && break
  echo "worker exited with code $code; restarting in 2s (unfinished runs are recovered by the reaper)"
  sleep 2
done
wait "$WORKER" 2>/dev/null   # let the worker finish its graceful shutdown
wait "$WEB"
