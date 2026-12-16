---
name: secrets-management
description: Environment variables, secrets management, multi-environment strategy using Vault, Dokploy, and direnv. Use this skill when working with configuration, secrets, environment setup, or deployment pipelines.
---

# Secrets & Environment Management

Operational how-to only. The **contracts live elsewhere** — read the owner, do
not restate it here (#1658):

- App secret contract (`config.py` → generated `.env.example` and
  `required-env.generated.json`), vault-agent injection flow, and cross-repo seam →
  [`common/runtime/deployment.md`](../../../common/runtime/deployment.md)
- Environment taxonomy (names, suffixes, isolation) →
  [`common/runtime/environments.md`](../../../common/runtime/environments.md)
- CI gates on env consistency → [`common/testing/ci-cd.md`](../../../common/testing/ci-cd.md)
- Env-var red lines (`NEXT_PUBLIC_` Dockerfile bake, config.py typing) →
  [`docs/agents/red-lines.md`](../../../docs/agents/red-lines.md)

Vault path convention: `secret/data/{project}/{environment}/{component}`
(e.g. `secret/data/finance_report/production/app`).

---

## Credentials cheat-sheet

| Credential | Purpose | Scope | Storage |
|------------|---------|-------|---------|
| `VAULT_TOKEN` (iac-runner only) | Deploy-time secret supply: copies `human` values from 1Password into Vault, generates `runtime` ones, restarts agent + app when a value changed | Bounded, short-TTL, minted in-container by AppRole login; used by `infra2` `SyncPipeline` v2 | iac-runner process env only — never in Finance Report CI, `.envrc`, a local `.env`, or 1Password |
| `VAULT_ROLE_ID` + `VAULT_SECRET_ID` | Runtime AppRole login → secret reading | Read-only, per-project/env/service | Dokploy ENV per service (injected by `infra2` `SyncPipeline` / `common.security.approle`) |
| `VAULT_ADDR` | vault-agent connect address | Non-secret but **required** (missing → agent hangs / service crash-loops on "Waiting for secrets") | Dokploy project-level ENV |
| `VAULT_APP_TOKEN` *(legacy)* | Retired for runtime auth; only checked for non-AppRole composes | Unused today | Dokploy ENV — legacy fallback only |

- Nobody on the Finance Report side ever uses `VAULT_ROOT_TOKEN`: it is infra2's
  bootstrap-only credential (`bootstrap/05.vault`, AppRole + policy setup).
  Application containers, Finance Report CI, and every playbook below hold no
  Vault token at all.
- Human-issued values (a third-party API key such as `LLM_API_KEY`) go into
  1Password (`Infra2` vault, item `finance_report/{env}/app`); the next deploy's
  secret supply copies them into Vault. Nobody types into Vault — a direct write
  is break-glass and infra2's daily reconcile reports it as drift.
- AppRole creds are injected by infra2 into each service's Dokploy ENV — never
  in `.envrc`, a local `.env`, or committed anywhere. Never shared across
  services.
- Infra automation vars (`DOKPLOY_API_KEY`, `VAULT_ADDR`, `VPS_HOST`) are
  direnv/CI-managed, not application config.

---

## Workflow: adding a new variable

1. Add to `apps/backend/src/config.py` with type + default
   (`Field(validation_alias=...)`).
2. Regenerate `common/runtime/required-env.generated.json` (`PYTHONPATH=apps/backend uv run --project apps/backend python -m infra2_sdk.config export src.config:Settings --source apps/backend/src/config.py::Settings --json common/runtime/required-env.generated.json`).
3. Validate: `make env-check` (runs `python -m common.testing.preflight --gate env-manifests`, the CI gate).
4. Name its producer in `apps/backend/src/config.py` `Settings` (`Field(..., json_schema_extra=...)` via `_f(..., source=...)`): `human` → the operator puts the value in 1Password and the
   deploy copies it into Vault; `runtime` → the deploy generates it; `decision` →
   infra2 states it in the compose env for `finance_report/app` (needs an infra2
   compose PR); omitted → `code` default, never stored. Regenerate
   `common/runtime/required-env.generated.json` via `infra2_sdk.config export`: infra2 renders its vault-agent
   template and policy from it, so there is no hand-written `secrets.ctmpl` to
   edit and no git pointer to update here.

Frontend: `NEXT_PUBLIC_*` values are frozen at build time — they must be
`ARG`+`ENV` in `apps/frontend/Dockerfile` (red line).

---

## Debugging environment issues

Check the sources in order:

```bash
rg -c '^<VAR>=' .env                                      # 1. local file (key presence without echoing value)
# 2. Live status from infra2 workspace: uv run --locked python -m tools.harness status --fetch --online
# 3. Vault (masked; infra2 repo, bounded token — never the root token):
invoke env.list-all --project=finance_report --service=app
# 4. Container runtime (via SSH to VPS host):
ssh <vps-host> docker exec finance_report-backend env
```

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Variable not found | Wrong/missing `source=` metadata on `Settings` in `apps/backend/src/config.py` (a `code` default is never rendered; a `decision` value must be in infra2's compose env) | Fix the `source=` classification, regenerate the manifest; infra2 re-renders the template from it |
| Vault render failed / "Waiting for secrets" timeout | `ENVIRONMENT` or `VAULT_ADDR`/AppRole creds missing in container | Fix the Dokploy ENV; re-run `infra2` `reconcile-iac-inputs.yml` / `SyncPipeline` v2 if creds absent |
| `NEXT_PUBLIC_` empty in browser | Not in Dockerfile ARG | Add ARG + ENV, rebuild |
| CORS error | `CORS_ORIGINS` mismatch — a `decision` value stated in infra2's compose env, not in Vault | Change it in the infra2 compose / `compose_env_overrides` and redeploy |
| Variable not updating | Vault updated but container not restarted / stale Dokploy ENV | Redeploy the release tag |

Runtime validation: `cd apps/backend && uv run python -m src.boot --mode critical` (boot checks DB/S3/Redis/AI key).

---

## Operational playbooks

### Change a production `human` secret (e.g. `LLM_API_KEY`)

Human values live in 1Password; the deploy copies them into Vault. No Vault
token is involved at any step on the Finance Report side.

```bash
# 0. STOP: steps 1-3 change production (Root section `Production reservation`). Get the owner's approval of this production secret change
#    and of the version_ref, with the owner present, first. A dry run needs none.
# 1. Put the new value in 1Password (Infra2 vault, item finance_report/production/app).
#    From the infra2 repo this writes 1Password only, never Vault:
invoke env.set KEY=VALUE --project=finance_report --env=production --service=app --type=root_vars
# 2. Step 3 redeploys production under the approval from step 0.
# 3. Redeploy the CURRENT release tag through the infra2 production path (reconcile-iac-inputs.yml, promote_prod=true).
#    infra2's secret supply — running in the iac-runner under its own bounded
#    VAULT_TOKEN — copies the changed value into Vault and restarts vault-agent + backend.
#    Check prod-queue in infra2 first (must exit 0 before dispatch):
cd "$WS_PATH/infra2" && uv run --locked python -m tools.harness prod-queue
gh workflow run reconcile-iac-inputs.yml -R wangzitian0/infra2 -f promote_prod=true -f after=vX.Y.Z
# Verify at https://report.zitian.party/api/health and SigNoz logs
```

### Rotate the JWT secret

`SECRET_KEY` is a `runtime` value: the deploy generated it once and it lives only
in Vault. Replacing it is the one sanctioned direct Vault write — break-glass, run
by an infra2 operator from the infra2 repo with a bounded token (never the root
token); the daily reconcile reports the write.

```bash
# STOP: this writes a production secret (Root section `Production reservation`). It logs every user out. Get the owner's
# approval, with the owner present, before this command.
invoke env.set SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  --project=finance_report --env=production --service=app --break-glass
# Then redeploy the CURRENT release tag (infra2 reconcile-iac-inputs.yml, as above). Old tokens stay
# valid until ACCESS_TOKEN_EXPIRE_MINUTES elapses — verify an old bearer still works.
```

### Add a new environment

Register the environment in infra2's service registry first, then deploy via
the `deploy_v2` front door (never the retired app-side Dokploy bash path).
Put the `human` values in the 1Password item `finance_report/<env>/app`; the
first deploy's secret supply creates and fills
`secret/data/finance_report/<env>/app` (generating the `runtime` values) and
the compose sets `ENVIRONMENT` plus the `decision` values.

---

## The Proof

```bash
uv run --project apps/backend python -m common.testing.preflight --gate env-manifests   # layer consistency (CI gate)
cd apps/backend && uv run python -m src.boot --mode critical  # runtime boot check
# From infra2: verify keys present via masked wrapper (never raw vault kv get):
cd "$WS_PATH/infra2-sdk-dev" && invoke env.list-all --project=finance_report --service=app
cd apps/frontend && npm run build && grep -r "NEXT_PUBLIC_APP_URL" .next/static
```
