from __future__ import annotations

import logging
import os
import threading
import types
from collections import defaultdict
from unittest import mock
from uuid import uuid4

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

import src.observability.worker_telemetry as worker_telemetry
from src import statement_flow
from src.observability import telemetry_metrics

pytestmark = pytest.mark.no_db


class CapturingMetricExporter(MetricExporter):
    instances: list[CapturingMetricExporter] = []

    def __init__(self, endpoint: str = "", **_kw: object) -> None:
        super().__init__()
        self.batches: list[object] = []
        self._lock = threading.Lock()
        CapturingMetricExporter.instances.append(self)

    def export(self, metrics_data, **_kw: object) -> MetricExportResult:
        with self._lock:
            self.batches.append(metrics_data)
        return MetricExportResult.SUCCESS

    force_flush = lambda self, timeout_millis=10000, **_kw: True
    shutdown = lambda self, timeout_millis=30000, **_kw: None
    points = lambda self, name: [
        p
        for b in self.batches
        for rm in b.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
        if m.name == name
        for p in m.data.data_points
    ]
    service_names = lambda self: {
        str(rm.resource.attributes.get("service.name")) for b in self.batches for rm in b.resource_metrics
    }


class CapturingLogExporter:
    instances: list[CapturingLogExporter] = []

    def __init__(self, *_a: object, **_kw: object) -> None:
        self.bodies: list[str] = []
        CapturingLogExporter.instances.append(self)

    def export(self, batch):
        from opentelemetry.sdk._logs.export import LogExportResult

        self.bodies.extend(str(getattr(item, "log_record", item).body) for item in batch)
        return LogExportResult.SUCCESS

    force_flush = lambda self, timeout_millis=10000, **_kw: True
    shutdown = lambda self, timeout_millis=30000, **_kw: None


def _fresh_process(monkeypatch) -> None:
    from opentelemetry import _logs as otel_logs, trace as otel_trace

    for getter in (otel_metrics.get_meter_provider, otel_trace.get_tracer_provider, otel_logs.get_logger_provider):
        prov = getter()
        if hasattr(prov, "shutdown"):
            try:
                prov.shutdown()
            except Exception:
                pass
    for target, attr, value in (
        (worker_telemetry, "_configured", False),
        (worker_telemetry, "_telemetry", None),
        (otel_metrics._internal, "_METER_PROVIDER", None),
        (otel_metrics._internal._METER_PROVIDER_SET_ONCE, "_done", False),
        (otel_trace, "_TRACER_PROVIDER", None),
        (otel_trace._TRACER_PROVIDER_SET_ONCE, "_done", False),
        (otel_logs._internal, "_LOGGER_PROVIDER", None),
        (otel_logs._internal._LOGGER_PROVIDER_SET_ONCE, "_done", False),
    ):
        monkeypatch.setattr(target, attr, value)
    telemetry_metrics._clear_metrics_state()


@pytest.fixture
def _restore_environ():
    """`worker_telemetry._apply_worker_env` writes OTEL_* into `os.environ`; undo it after the test."""
    with mock.patch.dict(os.environ):
        yield


@pytest.fixture
def worker_env(monkeypatch, _restore_environ):
    import opentelemetry.exporter.otlp.proto.http._log_exporter as log_mod
    import opentelemetry.exporter.otlp.proto.http.metric_exporter as metric_mod
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as trace_mod
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class _NoopSpan(SpanExporter):
        export = lambda self, _s: SpanExportResult.SUCCESS
        force_flush = lambda self, timeout_millis=30000, **_kw: True
        shutdown = lambda self, **_kw: None

    CapturingMetricExporter.instances.clear()
    CapturingLogExporter.instances.clear()
    monkeypatch.setattr(metric_mod, "OTLPMetricExporter", CapturingMetricExporter)
    monkeypatch.setattr(log_mod, "OTLPLogExporter", CapturingLogExporter)
    monkeypatch.setattr(trace_mod, "OTLPSpanExporter", lambda *_a, **_kw: _NoopSpan())
    for k, v in (
        ("otel_exporter_otlp_endpoint", "http://collector:4318"),
        ("otel_service_name", "finance-report-backend"),
        ("otel_resource_attributes", "deployment.environment=development"),
    ):
        monkeypatch.setattr(worker_telemetry.settings, k, v)
    monkeypatch.setenv("ENVIRONMENT", "development")
    _fresh_process(monkeypatch)
    yield
    telemetry_metrics._clear_metrics_state()


def _job() -> dict[str, object]:
    return {
        "statement_id": str(uuid4()),
        "run_id": str(uuid4()),
        "filename": "x.pdf",
        "institution": None,
        "user_id": str(uuid4()),
        "account_id": None,
        "file_hash": "h",
        "storage_key": "k",
        "model": None,
        "request_id": "req-1",
    }


def _fake_use_case_factory(*, fail: bool = False):
    async def _exec(_j):
        if fail:
            telemetry_metrics.record_statement_parse_outcome(outcome="failure")
            raise RuntimeError("boom")
        telemetry_metrics.record_statement_parse_outcome(outcome="success")

    return lambda **_k: types.SimpleNamespace(execute=_exec)


async def test_flow_run_failure_missing_endpoint_and_flush(worker_env, monkeypatch) -> None:
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    with pytest.raises(RuntimeError, match="boom"):
        await statement_flow.parse_statement_flow.fn(job=_job(), use_case_factory=_fake_use_case_factory(fail=True))
    pts = CapturingMetricExporter.instances[0].points("finance.async_parse.failure")
    fail_vals = [p.value for p in sorted(pts, key=lambda p: p.time_unix_nano)]
    assert (
        {tuple(sorted(p.attributes.items())) for p in pts}
        == {(("error_type", "RuntimeError"), ("task", "statement_parse"))}
        and fail_vals
        and fail_vals[0] == 0
        and fail_vals[-1] == 1
        and set(fail_vals) <= {0, 1}
    )

    CapturingMetricExporter.instances.clear()
    _fresh_process(monkeypatch)
    monkeypatch.setattr(worker_telemetry.settings, "otel_exporter_otlp_endpoint", None)
    await statement_flow.parse_statement_flow.fn(job=_job(), use_case_factory=_fake_use_case_factory())
    assert CapturingMetricExporter.instances == [] and telemetry_metrics.is_metrics_export_active() is False

    from infra2_sdk.telemetry import Telemetry

    calls: list[int] = []
    tel = Telemetry(enabled=True)
    monkeypatch.setattr(tel, "force_flush", lambda timeout=5000: (calls.append(timeout), True)[1])
    monkeypatch.setattr(worker_telemetry, "_telemetry", tel)
    worker_telemetry.flush_worker_telemetry()
    assert calls == [10000]
