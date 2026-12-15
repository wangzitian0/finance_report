# syntax=docker/dockerfile:1.7
ARG PYTHON_IMAGE=python:3.12.12-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.9.18

FROM ${UV_IMAGE} AS uv-source

# Export locked requirements into separate third-party and infra2-sdk manifests
# so SDK bumps keep the heavy third-party layer cacheable in GHCR.
FROM ${PYTHON_IMAGE} AS deps-export
WORKDIR /app
COPY --from=uv-source /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock* ./
RUN set -eu; \
    uv export --frozen --no-dev --no-emit-project --no-header --no-annotate \
        -o /tmp/requirements-all.txt; \
    uv export --frozen --no-dev --no-emit-project --no-emit-package infra2-sdk \
        --no-header --no-annotate -o /tmp/requirements-thirdparty.txt; \
    python3 -c 'from difflib import SequenceMatcher; from pathlib import Path; tp = Path("/tmp/requirements-thirdparty.txt").read_text(encoding="utf-8").splitlines(keepends=True); all_req = Path("/tmp/requirements-all.txt").read_text(encoding="utf-8").splitlines(keepends=True); sdk = [line for tag, _i1, _i2, j1, j2 in SequenceMatcher(None, tp, all_req, autojunk=False).get_opcodes() if tag in ("insert", "replace") for line in all_req[j1:j2]]; assert any(line.startswith(("infra2-sdk ", "infra2-sdk==")) for line in sdk), sdk; Path("/tmp/requirements-sdk.txt").write_text("".join(sdk), encoding="utf-8")'; \
    test -s /tmp/requirements-sdk.txt

# Runtime stage
FROM ${PYTHON_IMAGE}
WORKDIR /app

# Install runtime libraries: curl for health checks and libpq5 for PostgreSQL drivers.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/app/.venv/bin:$PATH"

# Layer 1: third-party dependencies (cached independently of infra2-sdk bumps)
COPY --from=deps-export /tmp/requirements-thirdparty.txt /tmp/requirements-thirdparty.txt
RUN --mount=from=uv-source,source=/uv,target=/usr/local/bin/uv \
    uv venv /app/.venv && \
    uv pip install --no-cache --python /app/.venv/bin/python --require-hashes \
        -r /tmp/requirements-thirdparty.txt && \
    rm -f /tmp/requirements-thirdparty.txt

# Layer 2: infra2-sdk wheel only (--no-deps keeps Layer 1 cache hit on SDK bumps)
COPY --from=deps-export /tmp/requirements-sdk.txt /tmp/requirements-sdk.txt
RUN --mount=from=uv-source,source=/uv,target=/usr/local/bin/uv \
    uv pip install --no-cache --python /app/.venv/bin/python --no-deps --require-hashes \
        -r /tmp/requirements-sdk.txt && \
    rm -f /tmp/requirements-sdk.txt

# Build arguments
# NOTE: Declare GIT_COMMIT_SHA below slow dependency layers so commits do not bust
# apt-get or uv pip install caches, while remaining above the ENV that references it.
ARG GIT_COMMIT_SHA=unknown
# Inject Git SHA for runtime verification
ENV GIT_COMMIT_SHA="${GIT_COMMIT_SHA}"

# Copy application code and migration configuration.
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./alembic.ini
COPY scripts ./scripts

# Bake canonical env manifest via SDK CLI so container entrypoints can run `infra2_sdk.config assert`.
RUN /app/.venv/bin/python -m infra2_sdk.config export src.config:Settings \
    --source apps/backend/src/config.py::Settings \
    --json /app/required-env.generated.json

# Ensure shell scripts are executable and normalize Windows line endings.
RUN chmod +x scripts/*.sh && \
    sed -i 's/\r$//' scripts/entrypoint.sh scripts/prefect_worker_entrypoint.sh

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=15s --start-period=30s --retries=5 \
    CMD curl -fsS --max-time 12 http://127.0.0.1:8000/health || exit 1

# Use the entrypoint so bootstrapping logic runs before the app starts.
ENTRYPOINT ["/bin/bash", "scripts/entrypoint.sh"]
