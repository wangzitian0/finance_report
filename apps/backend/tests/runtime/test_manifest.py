from __future__ import annotations

import pytest
from infra2_sdk.config import EnvironmentTier
from infra2_sdk.service import Dependency, DependencyKind, DependencyStatus

from src.boot import Bootloader
from src.config import Settings, settings
from src.runtime import ADVISORY_DEPENDENCIES, ALL_DECLARED_DEPENDENCIES, DEPENDENCY_MANIFEST
from tests.runtime._env_classification import settings_env_keys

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
    assert {s.value for s in DependencyStatus} == {"present", "absent"}
