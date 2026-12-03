# CI/CD and Test Optimization SSOT — Test-Pipeline Half

> **SSOT Key**: `ci-cd` | Merge-time CI pipeline (`.github/workflows/ci.yml`). Deploy half: [common/runtime/ci-cd.md](../runtime/ci-cd.md).

## CI Job Structure

`.github/workflows/ci.yml` runs `changes` then fans out to `lint` and the test lanes:
- `changes` fans out to `lint`, `schema-migrations`, `backend` (seeded file shards), `backend-integration`, `frontend-build`, `frontend-vitest`, `frontend-playwright` (provider-free UI + telemetry emission), `tooling` (`tests/tooling/`), and `container-images` (`push` only on main push or `workflow_dispatch`; PR CI dry-runs staging image builds before merge when `image_build_required=true`).
- On PRs, routing derives positively from `common/testing/matrix.py` via `common/testing/change_classifier.py`:
  - `docs/**`, `AGENTS.md`, `README.md`, `vision.md`, `.github/workflows/docs.yml`, and `.github/copilot-instructions.md` are lightweight (`heavy_required=false`; only `lint` runs).
  - Pure `apps/backend/**` changes set `backend_required=true` (`schema-migrations`, `backend`, `backend-integration`) and skip `frontend-vitest` and `tooling`.
  - Pure `apps/frontend/**` changes set `frontend_changed=true` and `vitest_required=true` (`frontend-build`, `frontend-vitest`, `frontend-playwright`) and skip backend jobs and `tooling`.
  - `tests/e2e/**`, `tests/benchmarks/**`, `tests/fixtures/**`, `tests/tooling/**`, and `common/testing/**` (except `change_classifier.py`) set `tooling_required=true` (`tooling`) and skip backend/frontend runtime lanes.
  - Shared `common/<other>/**`, `runtime-hooks.manifest.json`, `.github/workflows/ci.yml`, `common/testing/change_classifier.py`, and unknown top-level paths fail closed (`backend_required=true`, `vitest_required=true`, `tooling_required=true`).
- In `lint`, `setup-frontend-env` runs only when `frontend_changed == 'true'`, `openapi_inputs_changed == 'true'` (`preflight.OPENAPI_INPUT_GLOBS`), or on non-PR events; static governance runs through `common.testing.preflight --tier=static --ci` (PR diff-scoped; `--all` on `main`), alongside `gitleaks-scan` and `check_pr_review_threads` (PRs only).
- `frontend-playwright` reuses the `.next` tarball artifact from `frontend-build` and runs the UI and telemetry emission suites against one `next start` server on frontend changes (`frontend_changed == 'true'`) and `workflow_dispatch`, skipping redundant frontend rebuilds on backend-only commits.
- `main`-only `container-images -> verify-sha-image-published` verifies the `:<sha>` tag digest in GHCR.
- `finish` aggregates all jobs, appends the `Pipeline time contract` summary (derived from `infra2_sdk.delivery.CELL_POLICIES` via `common.testing.github_workflow_timing_summary`), and uploads non-blocking `ci-post-telemetry` artifacts via `common.testing.ci_telemetry`.

### Env x Stage Contract

`ci-cd` separates environment taxonomy, pipeline stages, and GitHub Actions jobs; not every environment runs every pipeline stage.

#### Environment Axis

- `local`: developer workstation (focused single-process test, `python -m common.testing.preflight`)
- `pr`: GitHub PR/main CI runner proof before merge
- `staging`: post-merge deployed environment for `main` SHAs (`workflow_dispatch`)
- `prd`: production release environment

#### Pipeline Stage Axis

- `Changed/Affected UT`, `Lint/Static`, `Full UT`, `Integration`, `Regression/E2E`, `Image Build`, `Deploy Smoke`, `Provider Gate`, `Release Integrity`

#### Env x Stage Execution Matrix

Local runs are fast advisory gates; PR CI is the deterministic merge authority; staging and production are deployed-environment proof gates.

### Path Risk to Local Gate Matrix

Local verification is one command: the focused single-process test of the change (`pytest -n0 --no-cov -o addopts= <file>::<test> -x`). `git push` runs the cached static `python -m common.testing.preflight` gates. CI runs each suite.

### Coverage & Metric Semantics

- Coverage inclusion/omission lists live in `apps/backend/pyproject.toml` and `apps/frontend/vitest.config.ts`; neither enforces blocking percentage floors.
- On PRs, `backend`, `backend-integration`, `tooling`, and `frontend-vitest` run without coverage for fast `Pipeline time contract` turnaround; on `main` pushes and manual runs, `backend-coverage-gate` combines `cov-data-*` across `backend` and `backend-integration` (while `tooling` runs `--no-cov`), and `frontend-vitest` uploads Vitest coverage, reporting metrics non-blockingly into `ci-post-telemetry` for the live `/board/` dashboard.
- PR CI dry-runs staging image builds before merge; Main push CI, plus on-demand `workflow_dispatch` push immutable `:<sha>` images.
- CI observability artifacts (JUnit XML, run context, and non-PR coverage) upload on both success and failure (`if: always()`).

## PR Review Thread Merge Gate

`python -m common.testing.check_pr_review_threads` (run in `lint` on PRs) scores unresolved, non-outdated review threads by literal `severity:` label (`high = 1.0`, `middle`/`medium = 0.5`, `low = 0.25`, unlabelled = `0.5`) and exits 1 when the total score is `>= 1.0`. Resolved and outdated threads do not count, and Copilot review is optional and non-blocking (no special author rule).

## Test Optimization

- Backend shards use `python -m common.testing.backend_shard` (`--splitting-algorithm=least_duration` over `apps/backend/ci/backend-test-durations.json`), running `--no-cov` on PRs and emitting `cov-data-shard-*` on `main`.
- Provider-free journeys use seeded fixtures (`@pytest.mark.e2e` without `@pytest.mark.llm`).
- Related: [development.md](../meta/development.md) · [environments.md](../runtime/environments.md) · [coverage.md](./coverage.md) · [tdd.md](./tdd.md) · [common/runtime/ci-cd.md](../runtime/ci-cd.md)
