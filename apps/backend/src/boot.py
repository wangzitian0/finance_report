"""Unified environment bootloader for startup, CI dry-run, and smoke checks."""

from __future__ import annotations

import asyncio
import os
import sys
from enum import Enum

from infra2_sdk.config import EnvironmentTier, assert_env, resolve_tier
from infra2_sdk.service import ProbeResult

from src.config import (
    DEFAULT_LLM_ROLE_MODELS,
    LOCAL_TIERS,
    Settings,
    build_env_manifest,
    is_protected_tier,
    settings,
)
from src.observability import get_logger
from src.runtime import (
    ADVISORY_DEPENDENCIES,
    DEPENDENCY_MANIFEST,
    AnalyticsCheck,
    DatabaseCheck,
    LlmCheck,
    MarketDataCheck,
    ObjectStorageCheck,
    RedisCheck,
    TelemetryCheck,
    WorkflowEngineCheck,
    resolve_tier_or_production,
)

logger = get_logger(__name__)

DEVELOPMENT_SECRET_KEY = "dev_secret_key_change_in_prod"
DEVELOPMENT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/finance_report"
DEVELOPMENT_S3_SECRET_KEY = "minio_local_secret"
MODEL_PIN_TIERS = frozenset({EnvironmentTier.PRODUCTION, EnvironmentTier.LOCAL_DEV, EnvironmentTier.LOCAL_TEST})
MODEL_ROLE_FIELDS = ("large_model", "small_model", "multimodal_model")

_PROBE_METHODS = {
    "database": "_check_database",
    "object_storage": "_check_s3",
    "llm": "_check_ai_provider",
    "cache": "_check_cache",
    "workflow_engine": "_check_workflow_engine",
    "telemetry": "_check_telemetry",
    "analytics": "_check_analytics",
    "market_data": "_check_market_data",
}


def _env_names(field: str) -> tuple[str, ...]:
    """Return the env var names that set a settings field (its validation alias, else the upper-case field name)."""
    alias = Settings.model_fields[field].validation_alias
    return (alias,) if isinstance(alias, str) else (field.upper(),)


_SAFE_PRINT_FIELDS = (
    "debug",
    "environment",
    "base_currency",
    "ai_provider",
    "ai_base_url",
    "large_model",
    "small_model",
    "multimodal_model",
    "s3_endpoint",
    "s3_bucket",
    "cors_origin_regex",
    "otel_exporter_otlp_endpoint",
    "otel_service_name",
)
_SENSITIVE_PRINT_FIELDS = ("database_url", "ai_api_key", "s3_access_key", "s3_secret_key")


class BootMode(str, Enum):
    CRITICAL = "critical"
    FULL = "full"
    DRY_RUN = "dry-run"


class Bootloader:
    """Validate runtime configuration and external dependency reachability."""

    @staticmethod
    def _required_checks(tier: EnvironmentTier) -> tuple[dict[str, str], list[str]]:
        required = DEPENDENCY_MANIFEST.required_for(tier)
        probed = {name: _PROBE_METHODS[name] for name in required if name in _PROBE_METHODS}
        return probed, sorted(required - probed.keys())

    @staticmethod
    def _health_checks(tier: EnvironmentTier) -> dict[str, str]:
        """Return all probe methods for ``/health``: required checks plus advisory 3rd-party probes on VPS tiers."""
        probed, _ = Bootloader._required_checks(tier)
        checks = dict(probed)
        if tier in {EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION}:
            for dep in ADVISORY_DEPENDENCIES:
                checks.setdefault(dep.name, _PROBE_METHODS[dep.name])
        return checks

    @staticmethod
    async def validate(mode: BootMode = BootMode.CRITICAL, tier: EnvironmentTier | None = None) -> bool:
        if tier is None:
            tier = resolve_tier_or_production(
                settings.environment,
                github_actions=os.getenv("GITHUB_ACTIONS", "").lower() == "true",
            )
        logger.info("Bootloader starting validation", mode=mode.value, tier=tier.value)

        if not Bootloader._check_static_config():
            if mode == BootMode.CRITICAL:
                logger.critical("Static configuration check failed. Refusing to start.")
                sys.exit(1)
            return False

        if mode == BootMode.DRY_RUN:
            print("✅ Dry-run configuration check passed.")
            return True

        results = [await Bootloader._check_database()]
        if mode == BootMode.FULL:
            probed, unprobed = Bootloader._required_checks(tier)
            for name, method_name in sorted(probed.items()):
                if name != "database":
                    results.append(await getattr(Bootloader, method_name)())
            for name in unprobed:
                logger.warning(
                    "Declared-required dependency has no probe adapter yet (#1580); presence not asserted",
                    service=name,
                    tier=tier.value,
                )

        passed = True
        for res in results:
            if not res.ok:
                passed = False
                logger.error("Service check failed", service=res.name, error=res.detail, duration_ms=res.duration_ms)
            else:
                logger.info("Service check passed", service=res.name, duration_ms=res.duration_ms)

        if not passed:
            if mode == BootMode.CRITICAL:
                logger.critical("Critical service checks failed. Application cannot start.")
                sys.exit(1)
            return False

        logger.info("Bootloader validation successful")
        return True

    @staticmethod
    def print_config() -> None:
        if os.getenv("DEBUG", "").lower() not in ("true", "1", "yes"):
            return
        print("\n" + "=" * 60 + "\nConfig loaded (DEBUG mode)\n" + "=" * 60)
        for field in _SAFE_PRINT_FIELDS:
            value = getattr(settings, field, None)
            if value is not None:
                print(f"  {field}: {value}")
        print("")
        for field in _SENSITIVE_PRINT_FIELDS:
            print(f"  {field}: {'set' if getattr(settings, field, None) else 'not set'}")
        print("\nFields using defaults:")
        defaults_used = [f for f in _SAFE_PRINT_FIELDS if not any(os.getenv(n) for n in _env_names(f))]
        print("\n".join(f"  - {f}" for f in defaults_used) if defaults_used else "  (none)")
        print("=" * 60 + "\n")

    @staticmethod
    def _is_protected_runtime(environment: str) -> bool:
        if resolve_tier_or_production(environment) not in LOCAL_TIERS:
            return True
        app_url = str(getattr(settings, "next_public_app_url", "") or "").strip().lower()
        return app_url.startswith("https://") and "localhost" not in app_url and "127.0.0.1" not in app_url

    @staticmethod
    def _assert_sdk_environment(*, is_protected: bool = False) -> None:
        manifest = build_env_manifest()
        effective_environ = dict(os.environ)
        missing_injected: list[str] = []
        for field in manifest.fields:
            model_field = Settings.model_fields.get(field.field)
            if model_field is None:
                continue
            extra = model_field.json_schema_extra
            injected = isinstance(extra, dict) and bool(extra.get("injected", False))
            if not (field.required or injected) or field.empty_ok:
                continue
            val = getattr(settings, field.field, None)
            if isinstance(val, str):
                if not val.strip():
                    effective_environ.pop(field.env, None)
                    if is_protected and injected:
                        missing_injected.append(field.env)
                elif field.env not in effective_environ:
                    effective_environ[field.env] = val.strip()
            elif val is None:
                effective_environ.pop(field.env, None)
                if is_protected and injected:
                    missing_injected.append(field.env)
            else:
                effective_environ.setdefault(field.env, str(val))
        if missing_injected:
            raise RuntimeError(
                f"environment lacks {len(missing_injected)} value(s) manifest declares: "
                f"{', '.join(sorted(missing_injected))} -- names only; the deployment must inject them (#759)"
            )
        try:
            raw_env = str(effective_environ.get("ENVIRONMENT", "") or getattr(settings, "environment", "") or "")
            gh_actions = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
            resolved_tier = resolve_tier_or_production(raw_env, github_actions=gh_actions)
            assert_env(manifest, environ=effective_environ, tier=resolved_tier)
        except (RuntimeError, ValueError) as exc:
            _, _, missing_part = str(exc).partition(" variable(s): ")
            missing = [item.strip() for item in missing_part.split(",") if item.strip()]
            if not missing:
                raise
            raise RuntimeError(
                f"environment lacks {len(missing)} value(s) manifest declares: "
                f"{', '.join(missing)} -- names only; the deployment must inject them (#759)"
            ) from exc

    @staticmethod
    def _check_llm_roles(environment: str, *, github_actions: bool | None = None) -> bool:
        """Refuse an invalid model role at start, and a pinned role outside production, local_dev, and local_test."""
        try:
            settings.to_llm_settings(allow_empty_api_key=True)
        except ValueError as exc:
            logger.error("LLM settings are invalid", error=str(exc))
            return False
        in_gha = os.getenv("GITHUB_ACTIONS", "").lower() == "true" if github_actions is None else github_actions
        try:
            if resolve_tier(environment, github_actions=in_gha) in MODEL_PIN_TIERS:
                return True
        except ValueError:
            pass
        pinned = [
            _env_names(field)[0]
            for field in MODEL_ROLE_FIELDS
            if getattr(settings, field) != DEFAULT_LLM_ROLE_MODELS[field]
        ]
        if pinned:
            logger.error(
                "Only production, development and test may pin a model role: unset the variable to use the SDK default",
                environment=environment,
                variables=", ".join(pinned),
            )
        return not pinned

    @staticmethod
    def _check_static_config() -> bool:
        try:
            database_url = settings.database_url
            environment = str(getattr(settings, "environment", "")).lower()
            is_protected = Bootloader._is_protected_runtime(environment)
            Bootloader._assert_sdk_environment(is_protected=is_protected_tier(environment))
            if not Bootloader._check_llm_roles(environment):
                return False
            if is_protected:
                secret_key = getattr(settings, "secret_key", "")
                if not isinstance(secret_key, str) or not secret_key.strip():
                    logger.error("SECRET_KEY is required in protected environments", environment=environment)
                    return False
                normalized_secret = secret_key.strip()
                checks = (
                    (normalized_secret == DEVELOPMENT_SECRET_KEY, "Default development SECRET_KEY is forbidden"),
                    (len(normalized_secret.encode("utf-8")) < 32, "SECRET_KEY must be at least 32 bytes"),
                    (
                        str(database_url).strip() == DEVELOPMENT_DATABASE_URL,
                        "Default development DATABASE_URL is forbidden",
                    ),
                    (
                        str(getattr(settings, "s3_secret_key", "")).strip() == DEVELOPMENT_S3_SECRET_KEY,
                        "Default development S3_SECRET_KEY is forbidden",
                    ),
                )
                for failed, message in checks:
                    if failed:
                        logger.error(message, environment=environment)
                        return False
            return True
        except (ValueError, TypeError, AttributeError, RuntimeError, OSError) as exc:
            logger.error("Configuration load failed", error=str(exc), error_type=type(exc).__name__)
            return False

    @staticmethod
    async def _check_database() -> ProbeResult:
        return await DatabaseCheck(settings.database_url).probe()

    @staticmethod
    async def _check_s3() -> ProbeResult:
        return await ObjectStorageCheck(
            endpoint=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            region=settings.s3_region,
            bucket=settings.s3_bucket,
        ).probe()

    @staticmethod
    async def _check_ai_provider() -> ProbeResult:
        return await LlmCheck(
            api_key=getattr(settings, "ai_api_key", None),
            provider=settings.ai_provider,
            small_model=settings.small_model,
            multimodal_model=settings.multimodal_model,
            base_url=getattr(settings, "ai_base_url", None),
        ).probe()

    @staticmethod
    async def _check_cache() -> ProbeResult:
        return await RedisCheck(url=settings.redis_url).probe()

    @staticmethod
    async def _check_workflow_engine() -> ProbeResult:
        env_name = str(getattr(settings, "environment", "") or os.getenv("ENVIRONMENT", "") or "")
        tier = resolve_tier_or_production(
            env_name,
            github_actions=os.getenv("GITHUB_ACTIONS", "").lower() == "true",
        )
        return await WorkflowEngineCheck(
            api_url=settings.prefect_api_url,
            require_active_worker=tier in {EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION},
        ).probe()

    @staticmethod
    async def _check_telemetry() -> ProbeResult:
        return await TelemetryCheck(endpoint=settings.otel_exporter_otlp_endpoint).probe()

    @staticmethod
    async def _check_analytics() -> ProbeResult:
        return await AnalyticsCheck(
            api_url=settings.openpanel_api_url,
            client_id=getattr(settings, "openpanel_client_id", None),
        ).probe()

    @staticmethod
    async def _check_market_data() -> ProbeResult:
        return await MarketDataCheck(timeout_seconds=settings.market_data_yahoo_timeout_seconds).probe()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", type=str, default="full", choices=["critical", "full", "dry-run"])
    args = parser.parse_args()
    print(f"Bootloader: Running validation cycle (mode={args.mode})")
    try:
        success = asyncio.run(Bootloader.validate(BootMode(args.mode)))
    except KeyboardInterrupt:
        print("\nAborted.")
        sys.exit(130)
    print("✅ Validation check passed." if success else "❌ Validation check failed.")
    sys.exit(0 if success else 1)
