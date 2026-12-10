"""`DependencyManifest` — the declared external dependencies of the app."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum

from infra2_sdk.config import EnvironmentTier

__all__ = [
    "ADVISORY_DEPENDENCIES",
    "ALL_DECLARED_DEPENDENCIES",
    "AdvisoryDependency",
    "DEPENDENCY_MANIFEST",
    "Dependency",
    "DependencyKind",
    "DependencyManifest",
]

_ALL = frozenset(EnvironmentTier)
_VPS = frozenset({EnvironmentTier.PREVIEW, EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION})
_SP = frozenset({EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION})


class DependencyKind(str, Enum):
    CODE_DOMINANT = "code_dominant"
    MODEL_DOMINANT = "model_dominant"


@dataclass(frozen=True)
class Dependency:
    """One required external dependency declared by the application."""

    name: str
    kind: DependencyKind
    required_in: frozenset[EnvironmentTier]
    env_vars: frozenset[str]
    summary: str

    def __post_init__(self) -> None:
        if not self.name or not self.name.replace("_", "").isalnum():
            raise ValueError("dependency name must be a non-empty identifier")
        if not self.required_in:
            raise ValueError(f"dependency {self.name!r} must declare required_in tiers")
        if not self.env_vars:
            raise ValueError(f"dependency {self.name!r} must declare environment variables")
        if any(not k or k.upper() != k for k in self.env_vars):
            raise ValueError("dependency environment variables must be uppercase")


@dataclass(frozen=True)
class DependencyManifest:
    """Collection of declared required dependencies."""

    dependencies: tuple[Dependency, ...]

    def __iter__(self) -> Iterator[Dependency]:
        return iter(self.dependencies)

    def names(self) -> frozenset[str]:
        return frozenset(dep.name for dep in self.dependencies)

    def get(self, name: str) -> Dependency:
        for dep in self.dependencies:
            if dep.name == name:
                return dep
        raise KeyError(name)

    def required_for(self, tier: EnvironmentTier) -> frozenset[str]:
        return frozenset(dep.name for dep in self.dependencies if tier in dep.required_in)


@dataclass(frozen=True)
class AdvisoryDependency:
    """An optional 3rd-party dependency probed in `/health` without failing core readiness."""

    name: str
    kind: DependencyKind
    env_vars: frozenset[str]
    purpose: str
    fallback: str
    summary: str

    def __post_init__(self) -> None:
        if not self.name or not self.name.replace("_", "").isalnum():
            raise ValueError("advisory dependency name must be a non-empty identifier")
        if not self.env_vars:
            raise ValueError(f"advisory dependency {self.name!r} must declare environment variables")
        if any(not k or k.upper() != k for k in self.env_vars):
            raise ValueError("advisory dependency environment variables must be uppercase")


def _dep(
    name: str,
    kind: DependencyKind,
    required_in: frozenset[EnvironmentTier],
    *,
    env_vars: tuple[str, ...],
    summary: str,
) -> Dependency:
    return Dependency(
        name=name,
        kind=kind,
        required_in=required_in,
        env_vars=frozenset(env_vars),
        summary=summary,
    )


def _advisory(
    name: str,
    kind: DependencyKind,
    *,
    env_vars: tuple[str, ...],
    purpose: str,
    fallback: str,
    summary: str,
) -> AdvisoryDependency:
    return AdvisoryDependency(
        name=name,
        kind=kind,
        env_vars=frozenset(env_vars),
        purpose=purpose,
        fallback=fallback,
        summary=summary,
    )


DEPENDENCY_MANIFEST = DependencyManifest(
    dependencies=(
        _dep(
            "database",
            DependencyKind.CODE_DOMINANT,
            _ALL,
            env_vars=("DATABASE_URL",),
            summary="Postgres — the system of record (DATABASE_URL).",
        ),
        _dep(
            "object_storage",
            DependencyKind.CODE_DOMINANT,
            _ALL,
            env_vars=(
                "S3_ENDPOINT",
                "S3_ACCESS_KEY",
                "S3_SECRET_KEY",
                "S3_BUCKET",
                "S3_REGION",
                "S3_PUBLIC_ENDPOINT",
                "S3_PUBLIC_ACCESS_KEY",
                "S3_PUBLIC_SECRET_KEY",
                "S3_PUBLIC_BUCKET",
            ),
            summary="S3-compatible object storage for uploaded statements (S3_*).",
        ),
        _dep(
            "cache",
            DependencyKind.CODE_DOMINANT,
            _SP,
            env_vars=("REDIS_URL",),
            summary="Redis (REDIS_URL) — optional in the app-owned tiers and preview.",
        ),
        _dep(
            "workflow_engine",
            DependencyKind.CODE_DOMINANT,
            _SP,
            env_vars=("PREFECT_API_URL",),
            summary="Prefect (PREFECT_API_URL) — durable flows; in-process fallback in the app-owned tiers.",
        ),
        _dep(
            "telemetry",
            DependencyKind.CODE_DOMINANT,
            _VPS,
            env_vars=("OTEL_EXPORTER_OTLP_ENDPOINT",),
            summary="OTel exporter (OTEL_EXPORTER_OTLP_ENDPOINT).",
        ),
    )
)

ADVISORY_DEPENDENCIES: tuple[AdvisoryDependency, ...] = (
    _advisory(
        "llm",
        DependencyKind.MODEL_DOMINANT,
        env_vars=("LLM_PROVIDER", "LLM_API_KEY", "LLM_BASE_URL"),
        purpose="Statement extraction, AI classification suggestions, and financial advisor chat.",
        fallback="Deterministic CSV/manual review and degraded chat/suggestion error handling when provider blips.",
        summary="AI provider (LLM_*); zero-network config-presence advisory check on /health.",
    ),
    _advisory(
        "analytics",
        DependencyKind.CODE_DOMINANT,
        env_vars=("OPENPANEL_API_URL", "OPENPANEL_CLIENT_ID"),
        purpose="Product usage analytics tracking via OpenPanel.",
        fallback="Drop/skip analytics telemetry events without failing core request paths.",
        summary="OpenPanel product analytics (OPENPANEL_API_URL); zero-network config-presence advisory check on /health.",
    ),
    _advisory(
        "market_data",
        DependencyKind.CODE_DOMINANT,
        env_vars=("MARKET_DATA_YAHOO_TIMEOUT_SECONDS",),
        purpose="Report-side FX and market price fetches via Yahoo Finance.",
        fallback="Serve stored DB rates/prices and mark stale market data rather than failing /health.",
        summary="Yahoo Finance market-data fetch; zero-network config-presence advisory check on /health.",
    ),
)

ALL_DECLARED_DEPENDENCIES: tuple[Dependency | AdvisoryDependency, ...] = (
    *DEPENDENCY_MANIFEST,
    *ADVISORY_DEPENDENCIES,
)
