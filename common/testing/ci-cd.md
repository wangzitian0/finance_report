# CI/CD and Test Optimization SSOT — Test-Pipeline Half

> **SSOT Key**: `ci-cd` | Merge-time CI pipeline (`.github/workflows/ci.yml`). Deploy half: [common/runtime/ci-cd.md](../runtime/ci-cd.md).

## CI Job Structure

Every run of `.github/workflows/ci.yml` runs every check job; no changed path or event picks which ones:
- `lint`, `schema-migrations`, `backend` (the unit and API tests in one job, `pytest -n auto`), `backend-integration`, `frontend-vitest`, `tooling` (`tests/tooling/`), and `browser-e2e-smoke` (the images built, started and tested; see Verified Images and Scenario Benchmark).
- `finish`, the only required check, requires success of exactly these jobs: a failure, a cancellation, a skipped job or a job dropped from its `needs` fails it (proved by `tests/tooling/test_ci_jobs.py`).
- `publish-images` follows `finish`; it and `image-cache` run on every event except `pull_request`.
- In `lint`, static governance runs every gate (`common.testing.preflight --tier=static --all --ci`), alongside `gitleaks-scan` and `actionlint`.
- `lint` audits frontend production dependencies only on a PR that changes them. `.github/workflows/dependency-audit.yml` audits daily; it is not a required check and gates nothing.

### Verified Images

The chain of a commit's `:<sha7>` images (#3479):

1. `browser-e2e-smoke` builds both images from `docker-compose.yml` (`docker buildx bake`) and starts them with `docker-compose.e2e.yml` on top (`common/testing/image_stack.sh`). The model is the stub `tests/e2e/_stub_llm.py`; no real model is called.
2. The `ci_browser_smoke` journeys and then the scenario benchmark run against that stack, on pull requests and on `main`. A stack that does not start, a selection with no test, or a scenario case that does not pass fails the job. `image_release.py verify` records the image IDs, also as the job output `image_ids`.
3. `publish-images` runs after `finish`. It pushes the recorded images only on a `main` push or a manual run whose every check job passed, so a red commit has no image tag. It pushes only images whose IDs equal that job output, because any job of a run can overwrite the run's artifacts. An existing `:<sha7>` tag is never overwritten.
4. Each run writes one report (job summary and the `image-report` artifact): what was verified and which images were published.

`browser-e2e-smoke` runs the change's code and dependencies on the runner, so it holds `packages: read` only. `image-cache` writes `:buildcache` in a job of its own and does not count in the verdict of the commit.

### Scenario Benchmark

`browser-e2e-smoke` runs `python -m tests.benchmarks.ci_scenario_gate` after the journeys: every case of `tests/benchmarks/cases/` and the browser UI case of `run_financial_scenario_benchmark`, with AI features on and the stub model. It requires one `PASS` of each case in its `REQUIRED_CASES`: a failed, skipped or missing case fails the job. The ratchet floor of the runner does not apply there.

The stack fetches no market data, so the step first stores USD/SGD and USD/HKD in the stack's database, and it refuses a database on another host. The `financial_scenario_benchmark` hook of `scheduled_audit` still runs cases 1 to 6 on Staging with the real model and provider rates.

### Deployed Checks

`runtime-hooks.manifest.json` declares which checks each delivery cell runs; `common/testing/matrix.py` owns their tests.

| Where | Check | What it proves |
|---|---|---|
| `preview.post` | `health`, `preview_wiring` | The deploy answers, and its routes, auth gate, database and storage work as one app. No model call. It runs no journeys. |
| `preview.post` | `preview_real_model` (`report_only`) | One real chat answer and one photographed statement through the flow above. A failure does not fail the cell or the Preview record; the record of the gate names it (`report only, failed: preview_real_model`). |
| `staging.post` | `health`, `deterministic_worker_smoke`, `staging_core_e2e` | The deploy answers, the worker runs a task, and the `core_e2e` browser journeys pass. |
| [`sparse-soak.yml`](../../.github/workflows/sparse-soak.yml), daily | `sparse_soak` | The 12-month sparse-then-fill journey on the release that Staging serves. It gates nothing; a red run is the alert. |
| the same job | `staging_document_flows` | One document of each upload path (`tests/e2e/document_type_cases.py`) through the real model to approval and reports. It gates nothing. |
| the same job | [`files_to_report`](files_to_report.py) `--app` | Real published statements, uploaded at once, give the report of their owner. The table is on the page of the run; a wrong total is red. It gates nothing. |

A document flow is red when the flow does not work: the statement is rejected, it has no rows, its classification run failed or is missing, it cannot be approved (the balance chain does not close), or a report does not balance. It does not compare the model's reading field by field; the `scheduled_audit` oracle owns accuracy. No delivery cell blocks on a flow: Preview runs the photo alone and only reports, and the checks of `staging.post` declare its whole 600 s budget, which `infra2-sdk` owns.

The Preview backend reads the model key and the object store of Staging, so the uploaded photo stays in the Staging bucket. `infra2` honours `report_only` on Preview only: in every other cell a failing row blocks.

Each nightly run leaves its test users on Staging, with their statements, files and books: the API has no call that deletes them.

Only `preview_wiring` reads a failed health answer again (one dependency probe that timed out makes it `degraded`). Every other check needs its one health read healthy.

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
- PR CI builds and tests both images before merge; a `main` push or `workflow_dispatch` publishes the tested images as immutable `:<sha7>` tags.
- CI observability artifacts (JUnit XML, run context, and non-PR coverage) upload on both success and failure (`if: always()`).

## PR Review Thread Merge Gate

`ws-pr-gate` scores unresolved, non-outdated review threads by literal `severity:` label (`high = 1.0`, `middle`/`medium = 0.5`, `low = 0.25`, unlabelled = `0.5`) and exits 1 when the total score is `>= 1.0`. Resolved and outdated threads do not count, and Copilot review is optional and non-blocking (no special author rule).

## Test Optimization

- The backend unit/API tests run in one job (`pytest -n auto`). PRs run with `--no-cov`; `main` uploads `cov-data-backend`.
- Provider-free journeys use seeded fixtures (`@pytest.mark.e2e` without `@pytest.mark.llm`).
- Related: [development.md](../meta/development.md) · [environments.md](../runtime/environments.md) · [coverage.md](./coverage.md) · [tdd.md](./tdd.md) · [common/runtime/ci-cd.md](../runtime/ci-cd.md)
