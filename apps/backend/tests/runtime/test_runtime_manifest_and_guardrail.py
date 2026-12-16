from __future__ import annotations

import pytest
from infra2_sdk.config import EnvironmentTier
from infra2_sdk.service import ProbeResult

from src.boot import Bootloader
from src.config import Settings, settings
from src.runtime import ADVISORY_DEPENDENCIES, ALL_DECLARED_DEPENDENCIES, DEPENDENCY_MANIFEST
from src.runtime.base.manifest import Dependency, DependencyKind, DependencyManifest
from tests.runtime._env_classification import (
    NON_DEPENDENCY_CATEGORIES,
    NON_DEPENDENCY_ENV_FIELDS,
    check_env_classification,
    settings_env_keys,
)

pytestmark = pytest.mark.no_db

_CONFIG_BACKING = {
    "database": "database_url",
    "object_storage": "s3_endpoint",
    "llm": "ai_base_url",
    "cache": "redis_url",
    "workflow_engine": "prefect_api_url",
    "telemetry": "otel_exporter_otlp_endpoint",
    "analytics": "openpanel_api_url",
    "market_data": "market_data_yahoo_timeout_seconds",
}


def test_manifest_declares_the_known_external_dependencies() -> None:
    assert {d.name for d in ALL_DECLARED_DEPENDENCIES} == frozenset(_CONFIG_BACKING)
    assert DEPENDENCY_MANIFEST.names() == frozenset(
        {"database", "object_storage", "cache", "workflow_engine", "telemetry"}
    )
    assert {d.name for d in ADVISORY_DEPENDENCIES} == frozenset({"llm", "analytics", "market_data"})
    assert all(hasattr(settings, attr) for attr in _CONFIG_BACKING.values())
    all_keys = {key for field in Settings.model_fields for key in settings_env_keys(Settings, field)}
    for dep in DEPENDENCY_MANIFEST:
        assert dep.env_vars and dep.required_in, dep.name
        assert all(ev.isupper() and ev in all_keys for ev in dep.env_vars), dep.name
    for dep in ADVISORY_DEPENDENCIES:
        assert dep.env_vars and dep.purpose and dep.fallback and dep.summary, dep.name
        assert all(ev.isupper() and ev in all_keys for ev in dep.env_vars), dep.name

    with pytest.raises(ValueError):
        Dependency(
            name="x", kind=DependencyKind.CODE_DOMINANT, required_in=frozenset(), env_vars=frozenset({"X"}), summary="s"
        )
    assert {d.name for d in ALL_DECLARED_DEPENDENCIES if d.kind is DependencyKind.MODEL_DOMINANT} == {"llm"}
    assert all({"database", "object_storage"} <= DEPENDENCY_MANIFEST.required_for(t) for t in EnvironmentTier)
    for tier in EnvironmentTier:
        assert {"llm", "analytics", "market_data"}.isdisjoint(DEPENDENCY_MANIFEST.required_for(tier)), tier
    assert set(Bootloader._required_checks(EnvironmentTier.LOCAL_DEV)[0]) == {"database", "object_storage"}
    assert "cache" in DEPENDENCY_MANIFEST.required_for(
        EnvironmentTier.PRODUCTION
    ) and "cache" not in DEPENDENCY_MANIFEST.required_for(EnvironmentTier.PREVIEW)
    assert "workflow_engine" in DEPENDENCY_MANIFEST.required_for(
        EnvironmentTier.STAGING
    ) and "telemetry" in DEPENDENCY_MANIFEST.required_for(EnvironmentTier.PREVIEW)
    assert isinstance(ProbeResult(name="x", ok=True).ok, bool)


def test_every_config_env_var_is_classified() -> None:
    assert check_env_classification(Settings) == []
    assert any(
        "database_url" in e
        for e in check_env_classification(
            Settings, non_dependency_fields={**NON_DEPENDENCY_ENV_FIELDS, "database_url": "tuning"}
        )
    )
    all_keys = {key for field in Settings.model_fields for key in settings_env_keys(Settings, field)}
    assert all(ev in all_keys for dep in ALL_DECLARED_DEPENDENCIES for ev in dep.env_vars)

    stray = DependencyManifest(
        dependencies=(
            Dependency(
                name="ghost",
                kind=DependencyKind.CODE_DOMINANT,
                required_in=frozenset({EnvironmentTier.PRODUCTION}),
                env_vars=frozenset({"GHOST_BACKEND_URL"}),
                summary="stray",
            ),
        )
    )
    assert any("GHOST_BACKEND_URL" in e for e in check_env_classification(Settings, manifest=stray))

    declared = {ev for dep in ALL_DECLARED_DEPENDENCIES for ev in dep.env_vars}
    matched_count = 0
    for field_name in Settings.model_fields:
        keys = settings_env_keys(Settings, field_name)
        if keys & declared:
            assert keys <= declared, f"{field_name}: undeclared aliases {sorted(keys - declared)}"
            matched_count += 1
    assert matched_count > 0
    assert set(NON_DEPENDENCY_ENV_FIELDS.values()) <= NON_DEPENDENCY_CATEGORIES
    assert {
        "S3_PUBLIC_ENDPOINT",
        "S3_PUBLIC_ACCESS_KEY",
        "S3_PUBLIC_SECRET_KEY",
        "S3_PUBLIC_BUCKET",
    } <= DEPENDENCY_MANIFEST.get("object_storage").env_vars


def test_guardrail_rejects_an_unclassified_new_field() -> None:
    class WithStray(Settings):
        shiny_new_backend_url: str = "http://nowhere"

    assert any("shiny_new_backend_url" in e for e in check_env_classification(WithStray))


def test_storage_service_reuses_client_when_endpoint_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.runtime.extension import storage as storage_mod
    from src.runtime.extension.storage import StorageService

    assert not hasattr(storage_mod, "_S3_CLIENT_CACHE")
    assert not hasattr(storage_mod, "_REAL_BOTO3_CLIENT")
    storage_mod._cached_s3.cache_clear()
    monkeypatch.setattr(settings, "s3_endpoint", "http://minio.local:9000")
    monkeypatch.setattr(settings, "s3_bucket", "cache-test-bucket")
    monkeypatch.setattr(settings, "s3_access_key", "ak")
    monkeypatch.setattr(settings, "s3_secret_key", "sk")
    monkeypatch.setattr(settings, "s3_region", "us-east-1")
    monkeypatch.setattr(settings, "s3_public_endpoint", "https://public.minio.local")
    monkeypatch.setattr(settings, "s3_public_access_key", None)
    monkeypatch.setattr(settings, "s3_public_secret_key", None)

    first = StorageService()
    second = StorageService()
    assert first.client is second.client and first._sdk_s3 is second._sdk_s3
    assert first._public_sdk_s3 is second._public_sdk_s3

    monkeypatch.setattr(settings, "s3_endpoint", None)
    monkeypatch.setattr(settings, "s3_public_endpoint", None)
    moto_first = StorageService()
    moto_second = StorageService()
    assert moto_first.client is not moto_second.client
    storage_mod._cached_s3.cache_clear()
