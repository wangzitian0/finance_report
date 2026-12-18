# CI/CD and Test Optimization SSOT — Deploy Half

> **SSOT Key**: `ci-cd` (deploy half) | Post-merge staging/production deploy and E2E gates. Test pipeline: [common/testing/ci-cd.md](../testing/ci-cd.md).

## Deploy Implementation

- **Manual staging & promote-not-rebuild**: `main` CI pushes immutable `:<sha7>` images; `release-tag.yml` (the shared workflow) copies them to `:vX.Y.Z` when it cuts the tag. `infra2` dispatches `deploy_v2` manually (`workflow_dispatch`) and invokes `runtime-hooks.manifest.json` (`preview.post`, `staging.post`, `prod.post`, `scheduled_audit`).
- **Release tag from the green Preview verdict**: `.github/workflows/release-tag.yml` calls the shared `app-release-tag.yml` of `infra2-sdk` (#3470; `infra2-sdk#423`). It picks the newest commit of `main` that has no release tag and whose own newest Preview record passed (`delivery-ledger` branch of `infra2`; a record of a later commit never covers an earlier one), copies the `:<sha7>` images to `:vX.Y.Z` (`imagetools create --prefer-index=false`, digest read again), then creates the tag through the API. `ci.yml` has no tag trigger and no retag job: a tag that a person pushes gets no images, so release through the workflow. It runs every 15 minutes (`schedule`) and on `workflow_dispatch` (`dry_run` is the default there); a run that finds no untagged commit with a passing Preview record ends green and writes nothing.
- **Concurrency & parallel staging**: Manual staging dispatches serialize on `staging-deploy`; bypassing the serial bottleneck via `parallel staging` uses separate staging stacks.
- **Fail-closed release coordinates**: `infra2-sdk` release coordinates pin exact `version_ref` tags; the shared release-tag workflow reads the backend/frontend digests again after the copy; `boot.py` and `CONFIGURATION_SHA256` prevent stale config deploys.
- **AI/OCR Canary vs Audit Replay**:
  - `AI/OCR Canary` (`corpus: canary` in `scheduled_audit`): runs `tests/e2e/test_brokerage_upload_to_portfolio_value.py` via API Bearer auth against the deployed VPS (`glm-5.3-flash`).
  - `Audit Replay` (`corpus: audit_replay` in `scheduled_audit`; `audit-replay.yml` deleted in #2831): `audit_replay` runs all non-canary live-LLM journeys asynchronously without blocking production promotion.
- **Honest deploy smoke**: SDK-inherited `smoke` (`infra2_sdk.delivery poll`) and `health` (`infra2_sdk.delivery surface`) verify version/SHA parity and public route status codes, while [`tests/e2e/test_runtime_surface_smoke.py`](../../tests/e2e/test_runtime_surface_smoke.py) probes nested `/api/health` checks (`database`, `object_storage`, all required checks, and `market_data` on Staging), CORS preflight, SSR routes, auth gates, and non-prod `POST /api/auth/login` round-trips (`prod` stays read-only).
- **Incident triage**: Owned by [runtime-incident-response.md](./runtime-incident-response.md). See [DELIVERY_ENGINE_RECOMMENDATIONS.md](../../docs/project/DELIVERY_ENGINE_RECOMMENDATIONS.md).
