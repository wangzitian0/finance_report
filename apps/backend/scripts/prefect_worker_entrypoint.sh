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
  python3 - <<'EOF'
import os
from pathlib import Path
from infra2_sdk.config import EnvironmentManifest, EnvironmentTier, assert_env
from src.runtime import resolve_tier_or_production

_BACKEND_HTTP_OR_OPTIONAL_WORKER_ENVS = frozenset({
    "API_RATE_LIMIT_REQUESTS",
    "CORS_ORIGINS",
    "DEBUG",
    "NEXT_PUBLIC_APP_URL",
    "OPENPANEL_API_URL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_RESOURCE_ATTRIBUTES",
})
manifest = EnvironmentManifest.from_file(Path("/app/required-env.generated.json"))
worker_manifest = manifest.model_copy(
    update={"fields": tuple(f for f in manifest.fields if f.env not in _BACKEND_HTTP_OR_OPTIONAL_WORKER_ENVS)}
)
tier = resolve_tier_or_production(os.environ.get("ENVIRONMENT", ""))
if tier not in {EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION}:
    tier = EnvironmentTier.PRODUCTION
assert_env(worker_manifest, environ=os.environ, tier=tier)
EOF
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
