"""``runtime`` — the app↔external-world dependency boundary (BE implementation).

`PackageContract.implementations["be"]` for the `runtime` package; the spec
(ubiquitous language, invariants, roadmap) lives in `common/runtime/`. This
ships the `base` manifest/jobs/env-classification definitions and the `extension`
probe adapters (`boot.Bootloader` delegates its checks to them). The SDK types
(`Dependency`, `DependencyCheck`, `DependencyKind`, `DependencyManifest`,
`DependencyStatus`, `EnvironmentTier`, `ProbeResult`, `resolve_tier`)
live in `infra2_sdk.{config,service}` and must be imported directly from there.
"""

from __future__ import annotations

from src.runtime.base.env_classification import resolve_tier_or_production
from src.runtime.base.jobs import (
    BACKGROUND_JOBS,
    BACKGROUND_JOBS_BY_CLI,
    BACKGROUND_JOBS_BY_NAME,
    BackgroundJobSpec,
)
from src.runtime.base.manifest import (
    ADVISORY_DEPENDENCIES,
    ALL_DECLARED_DEPENDENCIES,
    DEPENDENCY_MANIFEST,
    AdvisoryDependency,
)
from src.runtime.extension.adapters import (
    AnalyticsCheck,
    DatabaseCheck,
    LlmCheck,
    MarketDataCheck,
    ObjectStorageCheck,
    RedisCheck,
    TelemetryCheck,
    WorkflowEngineCheck,
)
from src.runtime.extension.storage import StorageError, StorageService, redact_presigned_url
from src.runtime.extension.storage_sweep import sweep_orphaned_storage_objects

__all__ = [
    "ADVISORY_DEPENDENCIES",
    "ALL_DECLARED_DEPENDENCIES",
    "AdvisoryDependency",
    "AnalyticsCheck",
    "BACKGROUND_JOBS",
    "BACKGROUND_JOBS_BY_CLI",
    "BACKGROUND_JOBS_BY_NAME",
    "BackgroundJobSpec",
    "DEPENDENCY_MANIFEST",
    "DatabaseCheck",
    "LlmCheck",
    "MarketDataCheck",
    "ObjectStorageCheck",
    "RedisCheck",
    "StorageError",
    "StorageService",
    "TelemetryCheck",
    "WorkflowEngineCheck",
    "redact_presigned_url",
    "resolve_tier_or_production",
    "sweep_orphaned_storage_objects",
]
