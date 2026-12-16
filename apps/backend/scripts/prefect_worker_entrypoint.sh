#!/bin/bash
set -e

export PYTHONPATH=$PYTHONPATH:.

echo "🚀 Starting Prefect worker container entrypoint..."

# Wait for the vault-agent-rendered secrets file (this container mirrors the
# same bounded-wait pattern infra2's compose.yaml uses inline for the
# `backend` service's own entrypoint override — this is a separate container
# on the same shared /secrets volume, so it waits independently). Bounded,
# not infinite: an unbounded wait would hang forever on a misconfigured or
# failed vault-agent instead of failing fast and letting the container
# restart/alert (review finding on PR #1854).
echo "🔍 Waiting for Vault secrets to be rendered..."
max_wait_seconds=60
waited=0
while [ ! -f /secrets/.env ]; do
  if [ "$waited" -ge "$max_wait_seconds" ]; then
    echo "❌ Secrets file /secrets/.env not rendered after ${max_wait_seconds}s — vault-agent may be misconfigured or down."
    exit 1
  fi
  echo "  ⏳ Secrets not ready yet, retrying... (${waited}/${max_wait_seconds}s)"
  sleep 1
  waited=$((waited + 1))
done
echo "✅ Secrets file ready at /secrets/.env"

set -a
. /secrets/.env
set +a

if [ -f /app/required-env.generated.json ]; then
  python3 -m infra2_sdk.config assert /app/required-env.generated.json \
    --deployed \
    --exclude-env API_RATE_LIMIT_REQUESTS \
    --exclude-env CORS_ORIGINS \
    --exclude-env DEBUG \
    --exclude-env NEXT_PUBLIC_APP_URL \
    --exclude-env OPENPANEL_API_URL \
    --exclude-env OTEL_EXPORTER_OTLP_ENDPOINT \
    --exclude-env OTEL_RESOURCE_ATTRIBUTES
fi

# Idempotent: upserts the deployment by (flow name, deployment name) rather
# than duplicating it, so re-running on every container start/restart is safe.
python3 scripts/register_prefect_deployment.py

echo "🎬 Starting Prefect worker (pool: finance-report)..."
export PREFECT_WORKER_QUERY_SECONDS="${PREFECT_WORKER_QUERY_SECONDS:-1}"
# --type process: belt-and-suspenders auto-create if the pool is somehow
# missing (registration above already creates it) — non-interactive per
# Prefect's documented `worker start --pool <name> --type <type>` behavior.
# --limit bounds simultaneous child OS flow subprocesses so multi-PDF batch
# uploads do not exhaust container memory/DB connections and stall heartbeats.
exec prefect worker start --pool finance-report --type process --prefetch-seconds "${PREFECT_WORKER_PREFETCH_SECONDS:-5}" --limit "${PREFECT_WORKER_CONCURRENCY_LIMIT:-2}"
