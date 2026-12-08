"""OpenTelemetry bootstrap for Prefect flow-run processes (#2850, #2866)."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.telemetry import Telemetry

import src.config
from src.observability import telemetry_metrics
from src.observability.telemetry_metrics import configure_otel_metrics, flush_otel_metrics

settings = src.config.settings
DEFAULT_WORKER_SERVICE_NAME = "finance-report-worker"
_configured = False
_telemetry: Telemetry | None = None


def _apply_worker_env() -> str:
    service_name = os.environ.get("OTEL_SERVICE_NAME") or DEFAULT_WORKER_SERVICE_NAME
    settings.otel_service_name = service_name
    os.environ["OTEL_SERVICE_NAME"] = service_name
    if settings.otel_exporter_otlp_endpoint:
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = settings.otel_exporter_otlp_endpoint
    if settings.otel_resource_attributes:
        os.environ.setdefault("OTEL_RESOURCE_ATTRIBUTES", settings.otel_resource_attributes)
    os.environ.setdefault("ENVIRONMENT", settings.environment)
    return service_name


def flush_worker_telemetry() -> None:
    """Force-flush SDK metric, log, and trace providers for a worker flow run."""
    flush_otel_metrics()
    if _telemetry is None or not _telemetry.enabled:
        return
    if not _telemetry.force_flush(10000):
        logging.getLogger(__name__).warning("OTEL flush failed")


@contextmanager
def flow_run_telemetry() -> Iterator[None]:
    """Run a worker flow inside ``infra2_sdk.telemetry.Telemetry.init`` with metrics priming and flush."""
    global _configured, _telemetry
    if not settings.otel_exporter_otlp_endpoint:
        yield
        return
    if _configured:
        try:
            yield
        finally:
            flush_worker_telemetry()
        return

    service_name = _apply_worker_env()
    log_level = logging.DEBUG if settings.debug else logging.INFO
    manifest = EnvironmentManifest.from_model(
        src.config.Settings,
        source="apps/backend/src/config.py::Settings",
        overrides=src.config.ENV_SOURCE_CLASSES,
    )
    try:
        with Telemetry.init(service_name, manifest=manifest, log_level=log_level) as telemetry:
            _telemetry = telemetry
            if telemetry.enabled:
                configure_otel_metrics()
                telemetry_metrics.enable_series_priming()
                _configured = True
            yield
    finally:
        _configured = False
        _telemetry = None
