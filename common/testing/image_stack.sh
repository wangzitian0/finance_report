#!/usr/bin/env bash
# Build the backend and frontend images from docker-compose.yml and start them (#3479).
#
#   start  build the images and start Postgres and MinIO, both in the background
#   up     wait for them, start the images just built and the stub model, check health
#   logs   print the build, dependency and container logs
#   cache  build the images only to write the :buildcache images of the registry
#
# Needs REGISTRY, IMAGE_PREFIX, SERVICE_VERSION and GIT_COMMIT_SHA, which compose reads.
# CACHE_READ=true makes `start` read the :buildcache images. Only `cache` writes them.
set -euo pipefail

state="${RUNNER_TEMP:?}/image-stack"
compose=(docker compose -f docker-compose.yml -f docker-compose.e2e.yml --profile infra --profile app)

background() { # name, command...
  local name="$1"
  shift
  {
    if "$@"; then touch "$state/$name.ready"; else touch "$state/$name.failed"; fi
  } >"$state/$name.log" 2>&1 &
}

build_images() { # extra bake arguments
  local cache=() component ref
  for component in backend frontend; do
    ref="type=registry,ref=$REGISTRY/$IMAGE_PREFIX-$component:buildcache"
    if [ "${CACHE_READ:-}" = true ]; then cache+=(--set "$component.cache-from=$ref"); fi
    if [ "${CACHE_WRITE:-}" = true ]; then cache+=(--set "$component.cache-to=$ref,mode=max"); fi
  done
  # Plain single-manifest images: legacy docker hosts cannot pull an OCI index
  # with attestations.
  docker buildx bake -f docker-compose.yml "$@" --provenance=false --sbom=false \
    ${cache[@]+"${cache[@]}"} backend frontend
}

start_dependencies() {
  "${compose[@]}" up -d --wait postgres minio && "${compose[@]}" run --rm --no-deps minio-init
}

wait_for() { # name
  local name="$1" deadline=$((SECONDS + ${STACK_WAIT_SECONDS:-600}))
  until [ -f "$state/$name.ready" ] || [ -f "$state/$name.failed" ]; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::$name did not finish"
      cat "$state/$name.log" 2>/dev/null || true
      return 1
    fi
    sleep 1
  done
  cat "$state/$name.log"
  if [ ! -f "$state/$name.ready" ]; then
    echo "::error::$name failed"
    return 1
  fi
}

healthy() { # url
  local deadline=$((SECONDS + ${STACK_WAIT_SECONDS:-120}))
  until curl -fsS "$1" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::no healthy answer from $1"
      return 1
    fi
    sleep 1
  done
}

logs() {
  cat "$state"/*.log "$state/proxy.out" 2>/dev/null || true
  "${compose[@]}" ps -a || true
  "${compose[@]}" logs --no-color --tail 200 || true
}

case "${1:-}" in
  start)
    rm -rf "$state"
    mkdir -p "$state"
    CACHE_WRITE=false
    background build build_images --load
    background dependencies start_dependencies
    ;;
  up)
    wait_for build
    wait_for dependencies
    "${compose[@]}" up -d --no-build --pull never backend frontend stub-llm
    # One origin for the journeys: /api/* to the backend, the rest to the frontend.
    "${PYTHON:-python3}" -m tests.e2e._local_proxy --host 127.0.0.1 --port 3000 \
      --backend-port 8000 --frontend-port 3001 >"$state/proxy.out" 2>&1 &
    healthy http://127.0.0.1:3000/api/health || { logs; exit 1; }
    healthy http://127.0.0.1:3000/frontend-version.json || { logs; exit 1; }
    ;;
  logs)
    logs
    ;;
  cache)
    CACHE_READ=true CACHE_WRITE=true build_images --set '*.output=type=cacheonly'
    ;;
  *)
    echo "usage: $0 start|up|logs|cache" >&2
    exit 2
    ;;
esac
