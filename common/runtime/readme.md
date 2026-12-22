# `runtime` — External Dependency Boundary

Owns dependency declarations (`DEPENDENCY_MANIFEST` & `ADVISORY_DEPENDENCIES` backed by `infra2_sdk.service.ProbeResult`), fail-closed probes (`ProbeResult` from `infra2_sdk.service`, `S3`/`Redis` from `infra2_sdk.storage`), and CD release coordinates/freshness (`sdk_pin.py`). CI test-selection stays in [common/testing/readme.md](../testing/readme.md).

## Invariants

1. **Declared => asserted**: Every declared dependency per `EnvironmentTier` has a check, substitute (`code-dominant` light substitute vs `model-dominant` input-keyed CI recording / real staging check), and smoke assertion.
2. **Absent => fail**: Missing declared dependencies mark `/health` `degraded` (HTTP 200) and fail smoke checks; no `skipped` fallback.
3. **Prod-required => SLA-bearing**: `DEPENDENCY_MANIFEST.required_for(EnvironmentTier.PRODUCTION)` declares mandatory production probes independently of feature flags.
4. **One env name per field**: No `Settings` field declares an alias chain, so an empty value cannot shadow another name (`tests/tooling/test_runtime_and_env_contracts.py::test_runtime_guard_proofs_12_to_14_vault_producers_aliases_and_sensitivity`).
5. **SDK pin stays in this repository**: `install-infra2-sdk` runs `common/runtime/sdk_pin.py` before the SDK is installed, so the reader uses only the standard library (`tests/tooling/test_runtime_and_env_contracts.py::test_runtime_sdk_pin_1_agreement_stdlib_cli_and_errors`). infra2-sdk has no replacement (wangzitian0/infra2-sdk#241).

## Background Jobs Manifest (`BACKGROUND_JOBS`)

`apps/backend/src/runtime/base/jobs.py` defines `BACKGROUND_JOBS` as the single registry for background loops and CLI triggers.
- Each `BackgroundJobSpec` declares `name`, `cli_name`, `concurrency`, `failure_metric`, `summary`, and `scheduler` (`"prefect"` or `"in_process"`).
- `apps/backend/src/main.py` starts every `scheduler="in_process"` loop in `lifespan` (`outbox_relay`; durable batch jobs run on Prefect pool `finance-report`) and exposes `run_background_job_once(cli_name)` for manual CLI replay of all registered jobs.
- `python -m common.runtime.dev.cli job --list` lists registered jobs and `python -m common.runtime.dev.cli job --run-once <cli_name>` executes one pass.
- Each `/health` check runs on a thread and an event loop of its own, so it does not wait behind the requests (`tests/infra/test_main.py::test_health_checks_keep_their_bound_while_the_request_loop_is_busy`). `DatabaseCheck.probe()` opens its own connection and takes none from the request pool (`tests/infra/test_database.py::test_health_database_check_answers_while_the_request_pool_is_full`). Read pool use from the `db.pool.checkedout` metric, not from `/health`.
- `RedisCheck.probe()` delegates directly to `infra2_sdk.storage.Redis.probe(write=False)` with secret redaction on failures.
- `ObjectStorageCheck.probe()` delegates directly to `infra2_sdk.storage.S3.probe(write=False)` for primary internal S3 reachability on `/health`.
- `LlmCheck.probe()` verifies provider HTTP reachability and Bearer auth on `/models` (or `/chat/completions` when `/models` returns 404/405).
- `TelemetryCheck.probe()` posts empty OTLP JSON to `/v1/traces` for HTTP(S) endpoints.
- `AnalyticsCheck.probe()` requires `OPENPANEL_CLIENT_ID` and verifies `ready: true` on OpenPanel `/healthcheck`.
- `llm`, `analytics`, and `market_data` are advisory (non-SLA) on `EnvironmentTier.STAGING` and `EnvironmentTier.PRODUCTION`: `/health` checks zero-network config presence (reporting `advisory_status="degraded"` without outbound HTTP calls or failing `checks`).

## Environment verification (the Three Gates)

`apps/backend/src/boot.py` runs one engine across three modes:
1. **Static (`dry-run`)**: Config/manifest integrity in CI/build.
2. **Startup (`critical`)**: DB connectivity, schema check, and protected-runtime secret validation on app boot (`sys.exit(1)` on failure).
3. **Health (`full`)**: Full dependency probes (`Redis`, `S3`, `LLM`) via `/health`, `infra2_sdk.delivery surface`, and `tests/e2e/test_runtime_surface_smoke.py`. Triage: [runtime-incident-response.md](./runtime-incident-response.md).
