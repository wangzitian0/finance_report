# CI/CD and Test Optimization SSOT — Test-Pipeline Half

> **SSOT Key**: `ci-cd` | Merge-time CI pipeline (`.github/workflows/ci.yml`). Deploy half: [common/runtime/ci-cd.md](../runtime/ci-cd.md).

## CI Job Structure

`.github/workflows/ci.yml` runs `changes` then fans out to `lint` and the test lanes:
- `changes` fans out to `lint`, `schema-migrations`, `backend` (seeded file shards), `backend-integration`, `frontend-build`, `frontend-vitest`, `tooling` (`tests/tooling/`), and `container-images` (`push` only on main push or `workflow_dispatch`; PR CI dry-runs staging image builds before merge when `image_build_required=true`).
- `changes` computes the lane plan (`common/testing/ci_lanes.py`) from the path flags in `common/testing/matrix.py`; every job `if` and `finish` read that plan.
- On PRs, the changed paths select the lanes:
  - `docs/**`, `AGENTS.md`, `README.md`, `vision.md`, `.github/workflows/docs.yml`, and `.github/copilot-instructions.md`: `lint` and `tooling`.
  - `apps/backend/**` and the files its tests read (`tests/fixtures/**`, `tests/e2e/fixtures/**`, `common/testing/__init__.py`, `common/testing/db_isolation.py`): `schema-migrations`, `backend`, `backend-integration`, `tooling`, and browser smoke with its `frontend-build`.
  - `apps/frontend/**`: `frontend-build`, `frontend-vitest`, `tooling`, and browser smoke.
  - Other `tests/e2e/**` and what browser smoke reads (`tests/benchmarks/**`, `common/testing/{provider_gate,sse_chat,test_selection,test_timing}.py`): `tooling` and browser smoke with its `frontend-build`.
  - Other `tests/tooling/**` and `common/testing/**`: `tooling`.
  - Shared `common/<other>/**` and `runtime-hooks.manifest.json`: the backend lanes, `frontend-vitest`, `tooling`, and browser smoke.
  - CI definition files (`matrix.CI_DEFINITION_PATHS`) and unknown paths fail closed: every test lane.
- On `main` pushes and manual runs, every test lane runs if any path outside the documentation set changed; a documentation-only push runs `lint`, `tooling`, and `container-images`.
- In `lint`, `setup-frontend-env` runs when `frontend_changed == 'true'`, `openapi_inputs_changed == 'true'`, or on non-PR events; static governance runs through `common.testing.preflight --tier=static --ci` (PR diff-scoped; `--all` on `main`), alongside `gitleaks-scan`.
- `lint` audits frontend production dependencies only on a PR that changes them. `.github/workflows/dependency-audit.yml` audits daily; it is not a required check and gates nothing.
- `container-images` inspects GHCR first on `main`/dispatch (`docker buildx imagetools inspect`) so already-published `:<sha>` tags stay immutable (write-once), and otherwise builds + pushes the commit image.
- `finish`, the only required check, requires success of every planned job and fails on any failure or cancellation.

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

Local verification is one command: the focused single-process test of the change (`pytest -n0 --no-cov -o addopts= <file>::<test> -x`). No git hook runs the static preflight: `make check` runs it (diffed against `origin/main`), and CI runs it on every PR. CI runs each suite.

### Coverage & Metric Semantics

- Coverage inclusion/omission lists live in `apps/backend/pyproject.toml` and `apps/frontend/vitest.config.ts`; neither enforces blocking percentage floors.
- On PRs, `backend`, `backend-integration`, `tooling`, and `frontend-vitest` run without coverage for fast `Pipeline time contract` turnaround; on `main` pushes and manual runs, `backend` and `backend-integration` emit `cov-data-*` artifacts (`tooling` runs `--no-cov`), and `frontend-vitest` uploads Vitest coverage without blocking merges or releases.
- PR CI dry-runs staging image builds before merge; Main push CI, plus on-demand `workflow_dispatch` push immutable `:<sha>` images.
- CI observability artifacts (JUnit XML, run context, and non-PR coverage) upload on both success and failure (`if: always()`).

## PR Review Thread Merge Gate

`ws-pr-gate` scores unresolved, non-outdated review threads by literal `severity:` label (`high = 1.0`, `middle`/`medium = 0.5`, `low = 0.25`, unlabelled = `0.5`) and exits 1 when the total score is `>= 1.0`. Resolved and outdated threads do not count, and Copilot review is optional and non-blocking (no special author rule).

## Test Optimization

- Backend shards use `python -m common.testing.backend_shard` (`--splitting-algorithm=least_duration` over `apps/backend/ci/backend-test-durations.json`), running `--no-cov` on PRs and emitting `cov-data-shard-*` on `main`.
- Provider-free journeys use seeded fixtures (`@pytest.mark.e2e` without `@pytest.mark.llm`).
- Related: [development.md](../meta/development.md) · [environments.md](../runtime/environments.md) · [coverage.md](./coverage.md) · [tdd.md](./tdd.md) · [common/runtime/ci-cd.md](../runtime/ci-cd.md)
