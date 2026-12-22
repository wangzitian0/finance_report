"""Runtime environment manifests, toolchain contract, lockfiles, SDK pin, jobs, and CSP."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from infra2_sdk.delivery import CELL_POLICIES, RuntimeHooksManifest

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "apps" / "backend"
for _path in (ROOT, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from common.runtime import sdk_pin  # noqa: E402
from common.runtime.sdk_pin import read_sdk_pin  # noqa: E402
from common.testing import preflight  # noqa: E402

HOOKS_PATH = ROOT / "runtime-hooks.manifest.json"


def _committed_manifest() -> dict:
    return json.loads((ROOT / preflight.BACKEND_MANIFEST).read_text(encoding="utf-8"))


def _by_env() -> dict:
    import src.config as real

    return {field.env: field for field in real.build_env_manifest().fields}


def _hooks_payload() -> dict:
    return json.loads(HOOKS_PATH.read_text(encoding="utf-8"))


def _write_hooks(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "runtime-hooks.manifest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_runtime_guard_proofs_11_env_manifest_check_passes_and_catches_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """"""
    assert preflight._gate_env_manifests(ROOT) == 0
    assert "[ENV-MANIFESTS] PASSED." in capsys.readouterr().out

    frontend = json.loads(
        (ROOT / preflight.FRONTEND_MANIFEST).read_text(encoding="utf-8")
    )
    assert {f["env"] for f in frontend["fields"]} == {
        "ENVIRONMENT",
        "EXTRA_CSP_CONNECT_SRC",
        "EXTRA_CSP_SCRIPT_SRC",
        "GIT_COMMIT_SHA",
        "NEXT_PUBLIC_API_URL",
        "NEXT_PUBLIC_APP_URL",
        "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
        "NEXT_PUBLIC_GIT_SHA",
        "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
        "OPENPANEL_API_URL",
        "OPENPANEL_CLIENT_ID",
        "OPENPANEL_ENVIRONMENT",
        "OPENPANEL_SCRIPT_URL",
        "SERVICE_VERSION",
    }
    frontend["fields"][0]["env"] = "ENV"
    bad = tmp_path / "required-env.manifest.json"
    bad.write_text(json.dumps(frontend), encoding="utf-8")
    errors = preflight.check_env_manifest_contracts(ROOT, frontend_manifest=bad)
    assert any("ENV is deprecated: use ENVIRONMENT" in err for err in errors), errors

    stale_frontend = json.loads(
        (ROOT / preflight.FRONTEND_MANIFEST).read_text(encoding="utf-8")
    )
    for entry in stale_frontend["fields"]:
        if entry["env"] == "OPENPANEL_API_URL":
            entry["empty_ok"] = True
    mismatch = tmp_path / "mismatch-required-env.manifest.json"
    mismatch.write_text(json.dumps(stale_frontend), encoding="utf-8")
    mismatch_errors = preflight.check_env_manifest_contracts(
        ROOT, frontend_manifest=mismatch
    )
    assert any("OPENPANEL_API_URL" in err for err in mismatch_errors), mismatch_errors


def test_runtime_guard_proofs_12_to_14_vault_producers_aliases_and_sensitivity() -> (
    None
):
    """"""
    import src.config as real

    committed = _committed_manifest()
    by_env_manifest = {entry["env"]: entry for entry in committed["fields"]}
    env_example_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_example_keys = {
        line.lstrip("# ").split("=", 1)[0].strip()
        for line in env_example_text.splitlines()
        if "=" in line
    }
    by_env = _by_env()
    by_field = {f.field: f for f in by_env.values()}
    injected_envs = [
        by_field[name].env
        for name, field in real.Settings.model_fields.items()
        if isinstance(field.json_schema_extra, dict)
        and field.json_schema_extra.get("injected")
    ]
    assert injected_envs, "no injected fields found — the gate would be vacuous"
    for env_name in injected_envs:
        assert env_name in by_env_manifest, env_name
        assert env_name in env_example_keys, (
            f"vault-tagged {env_name} missing from .env.example"
        )
    assert committed["source"] == preflight.BACKEND_MANIFEST_SOURCE
    assert committed["contract_version"] == 3
    api_key = by_env["LLM_API_KEY"]
    assert api_key.empty_ok is True and api_key.sensitive is True
    assert (
        by_env["OPENPANEL_CLIENT_ID"].empty_ok and by_env["S3_PUBLIC_BUCKET"].empty_ok
    )
    declared = {f.env for f in by_env.values()}
    for retired in (
        "ENV",
        "INFRA_ENVIRONMENT",
        "LARGE_MODEL",
        "SMALL_MODEL",
        "MULTIMODAL_MODEL",
        "PRIMARY_MODEL",
    ):
        assert retired not in declared, retired

    assert by_env["DATABASE_URL"].sensitive is True
    assert by_env["REDIS_URL"].sensitive is True

    cfg = real.Settings(
        _env_file=None,
        LLM_PROVIDER="zai",
        LLM_API_KEY="tok-canonical",
        LLM_BASE_URL="https://api.example.com/v1",
        LLM_SMALL_MODEL="custom-small",
    )
    llm = cfg.to_llm_settings()
    assert (llm.api_key, llm.base_url, llm.small_model) == (
        "tok-canonical",
        "https://api.example.com/v1",
        "custom-small",
    )
    legacy = real.Settings(
        _env_file=None,
        AI_API_KEY="tok-legacy",
        SMALL_MODEL="legacy-small",
        ENV="staging",
    )
    assert legacy.ai_api_key == ""
    with pytest.raises(ValueError, match="api_key is required"):
        legacy.to_llm_settings()
    assert legacy.small_model != "legacy-small"
    assert legacy.environment == "development"


def test_runtime_hooks_manifest_validation_and_cells(tmp_path: Path) -> None:
    assert preflight.runtime_hooks_gate_errors() == []

    for old_version in (1, 2):
        payload = _hooks_payload()
        payload["schema_version"] = old_version
        errors = preflight.runtime_hooks_gate_errors(_write_hooks(tmp_path, payload))
        assert len(errors) == 1 and "schema_version" in errors[0], errors

    payload = _hooks_payload()
    payload.pop("inherit", None)
    removed = {"health", "staging_core_e2e", "deterministic_worker_smoke"}
    payload["checks"] = [c for c in payload["checks"] if c["id"] not in removed]
    errors = preflight.runtime_hooks_gate_errors(_write_hooks(tmp_path, payload))
    assert "runtime-hooks.manifest.json: no check runs in cell 'staging.post'" in errors

    payload = _hooks_payload()
    payload.pop("inherit", None)
    payload["checks"] = [
        c for c in payload["checks"] if c["id"] not in {"health", "prod_readonly_smoke"}
    ]
    assert preflight.runtime_hooks_gate_errors(_write_hooks(tmp_path, payload)) == [
        "runtime-hooks.manifest.json: no check runs in cell 'preview.post'",
        "runtime-hooks.manifest.json: no check runs in cell 'prod.post'",
    ]

    payload = _hooks_payload()
    payload["checks"][1]["optional_env"] = [
        *payload["checks"][1].get("optional_env", []),
        "NOT_A_REAL_KEY",
    ]
    assert any(
        "'NOT_A_REAL_KEY'" in err
        for err in preflight.runtime_hooks_gate_errors(_write_hooks(tmp_path, payload))
    )

    hooks = RuntimeHooksManifest.from_file(HOOKS_PATH)
    assert hooks.inherit == "sdk"
    check_ids = [c.id for c in hooks.checks]
    assert "touched_files" not in check_ids

    def checks_for(cell: str) -> list:
        return [c for c in hooks.checks if cell in c.resolve_cells()]

    assert [c.id for c in checks_for("local.pre")] == [
        "local_backend_contracts",
        "local_frontend_static",
    ]
    assert (
        sum(c.timeout_seconds for c in checks_for("local.pre"))
        <= CELL_POLICIES["local.pre"].budget_seconds
    )
    assert [c.id for c in checks_for("ci.pre")] == ["local_backend_contracts"]
    # CI runs the journeys against the built images before it publishes them, so
    # Preview checks only that the deploy answers (#3479).
    assert [c.id for c in checks_for("preview.post")] == ["health"]
    assert [c.id for c in checks_for("staging.post")] == [
        "health",
        "deterministic_worker_smoke",
        "staging_core_e2e",
    ]
    assert (
        sum(c.timeout_seconds for c in checks_for("staging.post"))
        <= CELL_POLICIES["staging.post"].budget_seconds
    )
    assert [c.id for c in checks_for("prod.post")] == ["health", "prod_readonly_smoke"]
    assert [c.id for c in checks_for("scheduled_audit")] == [
        "health",
        "ai_provider_connectivity",
        "staging_ai_ocr",
        "audit_replay",
        "market_data_e2e",
        "pdf_corpus_oracle",
        "financial_scenario_benchmark",
    ]
    by_id = {c.id: c for c in hooks.checks}
    health_cmd = " ".join(by_id["health"].argv)
    assert "infra2_sdk.delivery surface" in health_cmd
    assert "--expected-version" in health_cmd
    assert "core_e2e" not in by_id
    # Staging's cell holds health 30 s + worker smoke 120 s + 450 s = 600 s, its whole budget.
    assert by_id["staging_core_e2e"].timeout_seconds == 450
    assert "--stage core_e2e --run" in " ".join(by_id["staging_core_e2e"].argv)
    assert by_id["prod_readonly_smoke"].writes is False
    for non_llm in (
        "health",
        "deterministic_worker_smoke",
        "staging_core_e2e",
        "market_data_e2e",
        "prod_readonly_smoke",
    ):
        assert "real_llm" not in by_id[non_llm].needs, non_llm
    assert "real_llm" in by_id["financial_scenario_benchmark"].needs

    audit_checks = checks_for("scheduled_audit")
    assert (
        sum(c.timeout_seconds for c in audit_checks)
        <= CELL_POLICIES["scheduled_audit"].budget_seconds
    )
    for oracle_id in ("pdf_corpus_oracle", "financial_scenario_benchmark"):
        cmd = " ".join(by_id[oracle_id].argv)
        assert "--json-report" in cmd
        assert "--output-summary" in cmd
        assert "HOOK_ARTIFACTS_DIR" in cmd


def test_runtime_sdk_pin_1_agreement_stdlib_cli_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """"""
    backend = tmp_path / "apps/backend"
    backend.mkdir(parents=True)
    version = "1.9.2"
    filename = f"infra2_sdk-{version}-py3-none-any.whl"
    url = f"https://github.com/wangzitian0/infra2-sdk/releases/download/v{version}/{filename}"
    project = "[project]\ndependencies = [" + json.dumps(f"infra2-sdk @ {url}") + "]\n"
    lock = (
        '[[package]]\nname = "infra2-sdk"\nversion = "1.9.2"\n'
        f'source = {{ url = "{url}" }}\n'
        f'wheels = [{{ url = "{url}", hash = "sha256:{"a" * 64}" }}]\n'
    )
    (backend / "pyproject.toml").write_text(project, encoding="utf-8")
    (backend / "uv.lock").write_text(lock, encoding="utf-8")
    assert read_sdk_pin(tmp_path) == (url, "a" * 64, filename)

    for corrupted in (
        lock.replace('version = "1.9.2"', 'version = "1.9.1"'),
        lock.replace('version = "1.9.2"', 'version = "latest"'),
        lock.replace("a" * 64, "not-a-digest"),
        lock.replace(url, url.replace("1.9.2", "1.9.3")),
        lock.replace(lock.splitlines()[-1], 'wheels = "invalid"'),
        lock.replace("wheels = [", "wheels = [42, "),
        lock.replace(f'"sha256:{"a" * 64}"', "42"),
        lock + lock,
    ):
        (backend / "uv.lock").write_text(corrupted, encoding="utf-8")
        with pytest.raises(ValueError, match="infra2-sdk"):
            read_sdk_pin(tmp_path)

    (backend / "uv.lock").write_text(lock, encoding="utf-8")
    (backend / "pyproject.toml").write_text(
        project.replace("1.9.2", "1.9.3"), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="infra2-sdk"):
        read_sdk_pin(tmp_path)

    monkeypatch.setattr(sys, "argv", ["common/runtime/sdk_pin.py"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "common/runtime/sdk_pin.py"), run_name="__main__")
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip().split() == list(read_sdk_pin(ROOT))

    stdlib_proc = subprocess.run(
        [sys.executable, "-S", str(ROOT / "common/runtime/sdk_pin.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert stdlib_proc.stdout.strip().split() == list(read_sdk_pin(ROOT))

    cli_root = tmp_path / "cli_root"
    cli_backend = cli_root / "apps/backend"
    cli_backend.mkdir(parents=True)
    for fn in ("pyproject.toml", "uv.lock"):
        (cli_backend / fn).write_bytes((ROOT / "apps/backend" / fn).read_bytes())
    monkeypatch.setattr(sdk_pin, "ROOT_DIR", cli_root)
    expected = read_sdk_pin(cli_root)
    assert sdk_pin.main([]) == 0
    assert capsys.readouterr().out == " ".join(expected) + "\n"
    with pytest.raises(SystemExit) as err_exc:
        sdk_pin.main(["--unexpected"])
    assert err_exc.value.code == 2
    (cli_backend / "uv.lock").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="uv.lock.*package"):
        sdk_pin.main([])


def test_backend_image_exports_manifest_and_entrypoints_assert_env() -> None:
    """Backend Dockerfile exports the canonical SDK manifest and both entrypoints run fail-closed assert_env."""
    from infra2_sdk.config import EnvironmentManifest, EnvironmentTier, assert_env

    dockerfile = (ROOT / "apps/backend/Dockerfile").read_text(encoding="utf-8")
    assert "infra2_sdk.config export src.config:Settings" in dockerfile
    assert "--json /app/required-env.generated.json" in dockerfile

    api_entry = (ROOT / "apps/backend/scripts/entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "infra2_sdk.config assert /app/required-env.generated.json" in api_entry
    assert (
        "infra2_sdk.config assert /app/required-env.generated.json --deployed"
        in api_entry
    )

    worker_entry = (
        ROOT / "apps/backend/scripts/prefect_worker_entrypoint.sh"
    ).read_text(encoding="utf-8")
    assert "infra2_sdk.config assert /app/required-env.generated.json" in worker_entry
    assert "--deployed" in worker_entry
    assert "--exclude-env" in worker_entry

    # Simulate Staging/Production prefect-worker env from infra2 compose (omits HTTP-only decision vars & OTEL).
    worker_excluded = frozenset(
        {
            "API_RATE_LIMIT_REQUESTS",
            "CORS_ORIGINS",
            "DEBUG",
            "NEXT_PUBLIC_APP_URL",
            "OPENPANEL_API_URL",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_RESOURCE_ATTRIBUTES",
        }
    )
    for excluded_var in worker_excluded:
        assert f"--exclude-env {excluded_var}" in worker_entry
    manifest = EnvironmentManifest.from_file(
        ROOT / "common/runtime/required-env.generated.json"
    )
    base_worker_env = {
        "ENVIRONMENT": "staging",
        "DATABASE_URL": "postgresql+asyncpg://user:pass@db:5432/app",
        "S3_ENDPOINT": "http://s3:9000",
        "S3_PUBLIC_ENDPOINT": "https://s3.example.test",
        "S3_BUCKET": "statements-staging",
        "S3_ACCESS_KEY": "ak",
        "S3_SECRET_KEY": "sk",
        "S3_PRESIGN_EXPIRY_SECONDS": "900",
        "SECRET_KEY": "x" * 32,
        "LLM_PROVIDER": "zai",
        "PREFECT_API_URL": "http://prefect:4200/api",
        "OTEL_SERVICE_NAME": "finance-report-worker",
        "GIT_COMMIT_SHA": "abcdef1",
        "CONFIGURATION_SHA256": "deadbeef" * 8,
    }
    assert_env(
        manifest,
        environ=base_worker_env,
        tier=EnvironmentTier.STAGING,
        exclude_envs=worker_excluded,
    )
    assert_env(
        manifest,
        environ={**base_worker_env, "ENVIRONMENT": "production"},
        tier=EnvironmentTier.PRODUCTION,
        exclude_envs=worker_excluded,
    )
    for required_worker_key in ("PREFECT_API_URL", "DATABASE_URL", "S3_BUCKET"):
        broken = {k: v for k, v in base_worker_env.items() if k != required_worker_key}
        with pytest.raises(ValueError, match=required_worker_key):
            assert_env(
                manifest,
                environ=broken,
                tier=EnvironmentTier.STAGING,
                exclude_envs=worker_excluded,
            )

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ENVIRONMENT: ${ENVIRONMENT:-development}" in compose
