from __future__ import annotations

import builtins
import sys
import types
from collections import defaultdict
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.observability import telemetry_metrics

pytestmark = pytest.mark.no_db
REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def reset_metrics_state():
    def _reset():
        telemetry_metrics._clear_metrics_state()
        telemetry_metrics.set_async_parse_in_flight(0)
        telemetry_metrics.set_db_pool_observer(None)

    _reset()
    yield
    _reset()


def install_fake_otel(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    def _inst():
        ns = types.SimpleNamespace(add_calls=[], record_calls=[])
        ns.add = lambda v, a: ns.add_calls.append((v, a))
        ns.record = lambda v, a: ns.record_calls.append((v, a))
        return ns

    meter = types.SimpleNamespace(
        counters=defaultdict(_inst), histograms=defaultdict(_inst), histogram_units={}, gauges={}
    )
    meter.create_counter = lambda name, **_kw: meter.counters[name]

    def _create_histogram(name, **kw):
        meter.histogram_units[name] = kw.get("unit")
        return meter.histograms[name]

    meter.create_histogram = _create_histogram
    meter.create_observable_gauge = lambda name, **kw: meter.gauges.__setitem__(name, kw["callbacks"])

    mods: dict[str, types.ModuleType] = {}
    for name in (
        "opentelemetry",
        "opentelemetry.metrics",
        "opentelemetry.exporter",
        "opentelemetry.exporter.otlp",
        "opentelemetry.exporter.otlp.proto",
        "opentelemetry.exporter.otlp.proto.http",
        "opentelemetry.exporter.otlp.proto.http.metric_exporter",
        "opentelemetry.sdk",
        "opentelemetry.sdk.metrics",
        "opentelemetry.sdk.metrics.export",
        "opentelemetry.sdk.resources",
    ):
        mod = types.ModuleType(name)
        mod.__path__ = []
        monkeypatch.setitem(sys.modules, name, mod)
        mods[name] = mod
        if "." in name:
            setattr(mods[name.rsplit(".", 1)[0]], name.rsplit(".", 1)[1], mod)

    mods["opentelemetry.metrics"].get_meter = lambda _n: meter
    mods["opentelemetry.metrics"].set_meter_provider = lambda _p: None
    mods["opentelemetry.metrics"].Observation = lambda v, attributes=None: (v, attributes or {})
    mods["opentelemetry.exporter.otlp.proto.http.metric_exporter"].OTLPMetricExporter = (
        lambda endpoint: types.SimpleNamespace(endpoint=endpoint)
    )
    mods["opentelemetry.sdk.metrics"].MeterProvider = lambda resource, metric_readers: types.SimpleNamespace(
        resource=resource, metric_readers=metric_readers
    )
    mods["opentelemetry.sdk.metrics.export"].PeriodicExportingMetricReader = lambda exporter: types.SimpleNamespace(
        exporter=exporter
    )
    mods["opentelemetry.sdk.resources"].Resource = types.SimpleNamespace(
        create=lambda attributes: types.SimpleNamespace(attributes=attributes)
    )
    return meter


def _enable_otel(
    monkeypatch: pytest.MonkeyPatch, endpoint: str | None = "http://collector:4318"
) -> types.SimpleNamespace:
    meter = install_fake_otel(monkeypatch)
    monkeypatch.setattr(telemetry_metrics.settings, "otel_exporter_otlp_endpoint", endpoint)
    monkeypatch.setattr(telemetry_metrics.settings, "otel_service_name", "finance-report-backend")
    monkeypatch.setattr(telemetry_metrics.settings, "otel_resource_attributes", "deployment.environment=staging")
    telemetry_metrics.configure_otel_metrics()
    return meter


def _obs_vals(obs) -> list[object]:
    return [item[0] if isinstance(item, tuple) else getattr(item, "value") for item in obs]


def test_configure_metrics_lifecycle_and_import_failure(monkeypatch) -> None:
    monkeypatch.setattr(telemetry_metrics.settings, "otel_exporter_otlp_endpoint", None)
    telemetry_metrics.mark_metrics_export_active(True)
    telemetry_metrics.configure_otel_metrics()
    assert not telemetry_metrics.is_metrics_export_active() and telemetry_metrics._instruments == {}

    meter = _enable_otel(monkeypatch)
    assert telemetry_metrics.is_metrics_export_active() is True
    assert "http.server.request.count" not in meter.counters and "http.server.request.duration" not in meter.histograms
    assert "finance.statement_parse.outcome" in meter.counters and "finance.ai_provider.latency" not in meter.histograms
    assert {"db.pool.size", "finance.async_parse.in_flight"} <= set(meter.gauges)

    telemetry_metrics.record_rate_limit_rejected(scope="global_api")
    monkeypatch.setattr(telemetry_metrics.settings, "otel_exporter_otlp_endpoint", None)
    telemetry_metrics.configure_otel_metrics()
    telemetry_metrics.record_rate_limit_rejected(scope="global_api")
    assert (
        not telemetry_metrics.is_metrics_export_active()
        and telemetry_metrics._instruments == {}
        and len(meter.counters["finance.rate_limit.rejected"].add_calls) == 1
    )

    _enable_otel(monkeypatch)
    real_import = builtins.__import__
    monkeypatch.delitem(sys.modules, "opentelemetry.metrics", raising=False)
    monkeypatch.setattr(
        builtins,
        "__import__",
        lambda n, *a, **kw: (_ for _ in ()).throw(ImportError("blocked"))
        if n == "opentelemetry" or n.startswith("opentelemetry.metrics")
        else real_import(n, *a, **kw),
    )
    telemetry_metrics.configure_otel_metrics()
    assert not telemetry_metrics.is_metrics_export_active() and telemetry_metrics._instruments == {}


async def test_red_metrics_record_low_cardinality_labels(monkeypatch) -> None:
    from httpx import ASGITransport, AsyncClient
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from src import main as main_module

    reader = InMemoryMetricReader()
    monkeypatch.setitem(
        main_module.app._native_telemetry.config, "meter_provider", MeterProvider(metric_readers=[reader])
    )
    monkeypatch.setitem(main_module.app._native_telemetry.config, "metrics", True)
    async with AsyncClient(transport=ASGITransport(app=main_module.app), base_url="http://test") as client:
        assert (await client.get("/openapi.json")).status_code == 200 and (await client.get("/health")).status_code in (
            200,
            503,
        )

    by_name = {
        m.name: [dict(dp.attributes or {}) for dp in m.data.data_points]
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert (
        "http.server.request.duration" in by_name
        and "http.server.request.count" not in by_name
        and "http.server.duration" not in by_name
    )
    attrs = by_name["http.server.request.duration"]
    assert any(
        a.get("http.route") == "/openapi.json"
        and a.get("http.response.status_code") == 200
        and a.get("http.request.method") == "GET"
        and "http.response.status_code_class" not in a
        for a in attrs
    )
    assert not any(a.get("http.route") == "/health" for a in attrs)


def test_endpoints_gauges_and_record_metrics(monkeypatch) -> None:
    pipeline = (REPO_ROOT / "apps/backend/src/extraction/extension/statement_pipeline.py").read_text(encoding="utf-8")
    flow = (REPO_ROOT / "apps/backend/src/statement_flow.py").read_text(encoding="utf-8")
    assert all(
        tok in pipeline
        for tok in ("run_with_async_parse_tracking", "statement_id=job.statement_id", "request_id=job.request_id")
    )
    assert all(
        tok in flow
        for tok in (
            "run_with_async_parse_tracking",
            "statement_id=parse_job.statement_id",
            "request_id=parse_job.request_id",
        )
    )

    meter = _enable_otel(monkeypatch)
    telemetry_metrics.set_async_parse_in_flight(3)
    telemetry_metrics.set_db_pool_observer(lambda: {"size": 5, "checkedout": 2, "overflow": 1})
    assert (
        telemetry_metrics._observe_async_parse_in_flight(),
        telemetry_metrics._observe_db_pool_size(),
        telemetry_metrics._observe_db_pool_checkedout(),
        telemetry_metrics._observe_db_pool_overflow(),
    ) == ([(3, {})], [(5, {})], [(2, {})], [(1, {})])
    pool = types.SimpleNamespace(size=lambda: 7, checkedout=lambda: 3, overflow=lambda: 1)
    telemetry_metrics.configure_database_pool_metrics(
        types.SimpleNamespace(sync_engine=types.SimpleNamespace(pool=pool))
    )
    assert (
        _obs_vals(telemetry_metrics._observe_db_pool_size()),
        _obs_vals(telemetry_metrics._observe_db_pool_checkedout()),
        _obs_vals(telemetry_metrics._observe_db_pool_overflow()),
    ) == ([7], [3], [1])

    telemetry_metrics.record_statement_parse_outcome(outcome="success", parser="csv")
    telemetry_metrics.record_reconciliation_match_outcome(outcome="accepted")
    telemetry_metrics.record_statement_classification_outcome(outcome="failed")
    telemetry_metrics.record_statement_classification_outcome(outcome="classified")
    telemetry_metrics.record_rate_limit_rejected(scope="global_api")
    assert meter.counters["finance.statement_parse.outcome"].add_calls == [(1, {"outcome": "success", "parser": "csv"})]
    assert meter.counters["finance.reconciliation.match.outcome"].add_calls == [(1, {"outcome": "accepted"})]
    assert meter.counters["finance.statement_classification.outcome"].add_calls == [
        (1, {"outcome": "failed"}),
        (1, {"outcome": "classified"}),
    ]
    assert (
        meter.counters["finance.rate_limit.rejected"].add_calls == [(1, {"scope": "global_api"})]
        and "finance.confidence_north_star" not in meter.histograms
    )


async def test_async_parse_tracking_success_and_failure(monkeypatch) -> None:
    observed: list[list[object]] = []

    async def ok_work() -> None:
        observed.append(_obs_vals(telemetry_metrics._observe_async_parse_in_flight()))

    async def fail_work() -> None:
        raise RuntimeError("provider failed with a compact safe summary")

    await telemetry_metrics.run_with_async_parse_tracking(ok_work())
    assert observed == [[1]] and _obs_vals(telemetry_metrics._observe_async_parse_in_flight()) == [0]

    meter = _enable_otel(monkeypatch)
    exc_calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        telemetry_metrics, "logger", types.SimpleNamespace(exception=lambda ev, **kw: exc_calls.append((ev, kw)))
    )
    with pytest.raises(RuntimeError):
        await telemetry_metrics.run_with_async_parse_tracking(
            fail_work(), statement_id="statement-123", request_id="request-123"
        )
    assert _obs_vals(telemetry_metrics._observe_async_parse_in_flight()) == [0]
    assert meter.counters["finance.async_parse.failure"].add_calls == [
        (1, {"task": "statement_parse", "error_type": "RuntimeError"})
    ]
    assert exc_calls == [
        (
            "statement.parse.async_task.failed",
            {
                "audit_event": "statement.parse.async_task.failed",
                "statement_id": "statement-123",
                "request_id": "request-123",
                "task_name": "statement_parse",
                "error_type": "RuntimeError",
                "safe_error_message": "provider failed with a compact safe summary",
            },
        )
    ]


@pytest.mark.parametrize(
    ("error_type", "status", "stage1"),
    [("ExtractionError", "rejected", "rejected"), ("TransactionIdentityReviewRequired", "parsed", "pending_review")],
)
async def test_parse_failure_state_and_log_contract_are_preserved(monkeypatch, error_type, status, stage1) -> None:
    from src.extraction import BankStatementStatus
    from src.extraction.extension import statement_parsing
    from src.extraction.orm.statement_summary import StatementSummary

    stmt = StatementSummary(id=uuid4(), status=BankStatementStatus.PARSING, confidence_score=90, balance_validated=True)
    db, warning, metric = AsyncMock(), MagicMock(), MagicMock()
    db.get.return_value = stmt
    monkeypatch.setattr(statement_parsing.logger, "warning", warning)
    monkeypatch.setattr(statement_parsing, "record_statement_parse_outcome", metric)
    await statement_parsing.handle_parse_failure(
        stmt,
        db,
        message="Generated failure for synthetic@example.com " + "x" * 400,
        phase="extraction_started",
        error_type=error_type,
    )
    assert (stmt.status.value, stmt.stage1_status.value, stmt.confidence_score, stmt.balance_validated) == (
        status,
        stage1,
        0,
        False,
    )
    db.rollback.assert_awaited_once()
    db.get.assert_awaited_once_with(StatementSummary, stmt.id, with_for_update={"key_share": True})
    db.commit.assert_awaited_once()
    logged = warning.call_args.kwargs
    assert warning.call_args.args == ("statement.parse.failed",) and len(logged["safe_error_message"]) <= 300
    assert (logged["audit_event"], logged["statement_id"], logged["phase"], logged["error_type"]) == (
        "statement.parse.failed",
        str(stmt.id),
        "extraction_started",
        error_type,
    )
    assert (
        "synthetic@example.com" not in logged["safe_error_message"]
        and "synthetic@example.com" not in stmt.validation_error
    )
    metric.assert_called_once_with(outcome="failure")


def test_record_core_loop_degraded_allowlist_and_priming(monkeypatch) -> None:
    meter = _enable_otel(monkeypatch)
    warnings: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        telemetry_metrics, "logger", types.SimpleNamespace(warning=lambda m, **kw: warnings.append((m, kw)))
    )

    telemetry_metrics.record_core_loop_degraded(stage="unlisted_stage", reason="TimeoutError")
    assert len(warnings) == 1 and meter.counters["finance.core_loop.degraded"].add_calls == []

    telemetry_metrics.enable_series_priming(True)
    telemetry_metrics.record_core_loop_degraded(stage="chat_suggestions", reason="TimeoutError")
    telemetry_metrics.record_core_loop_degraded(stage="chat_suggestions", reason="TimeoutError")
    assert meter.counters["finance.core_loop.degraded"].add_calls == [
        (0, {"stage": "chat_suggestions", "reason": "TimeoutError"}),
        (1, {"stage": "chat_suggestions", "reason": "TimeoutError"}),
        (1, {"stage": "chat_suggestions", "reason": "TimeoutError"}),
    ]


async def test_low_confidence_proportion_unit_stage_emissions_and_counter_priming(monkeypatch) -> None:
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from src.extraction import BankStatementStatus
    from src.extraction.extension import statement_classification_run, statement_parsing
    from src.extraction.orm.statement_summary import StatementSummary
    from src.reconciliation.extension import correction_loop
    from src.reconciliation.extension.transaction_classification import ClassificationOutcome, ClassificationPlan

    # 1. Verify unit="1" on both real OpenTelemetry MeterProvider and fake meter.
    reader = InMemoryMetricReader()
    real_provider = MeterProvider(metric_readers=[reader])
    real_meter = real_provider.get_meter("finance-report-backend")
    telemetry_metrics._create_instruments(real_meter)
    telemetry_metrics.record_low_confidence_proportion(proportion=0.25, source="extraction")
    exported = {
        m.name: m for rm in reader.get_metrics_data().resource_metrics for sm in rm.scope_metrics for m in sm.metrics
    }
    assert exported["finance.correction_loop.low_confidence_proportion"].unit == "1"

    meter = _enable_otel(monkeypatch)
    assert meter.histogram_units["finance.correction_loop.low_confidence_proportion"] == "1"

    # 2. Verify all 12 counters route through _add_counter zero-priming.
    meter = _enable_otel(monkeypatch)
    monkeypatch.setattr(telemetry_metrics, "flush_otel_metrics", lambda **_kw: None)
    telemetry_metrics.enable_series_priming(True)
    telemetry_metrics.record_statement_parse_outcome(outcome="success", parser="csv")
    telemetry_metrics.record_statement_classification_outcome(outcome="classified")
    telemetry_metrics.record_reconciliation_match_outcome(outcome="accepted")
    telemetry_metrics.record_rate_limit_rejected(scope="global_api")
    telemetry_metrics.record_llm_call_failure(call_site="test", kind="timeout")
    telemetry_metrics.record_async_parse_failure(error_type="RuntimeError")
    telemetry_metrics.record_financial_invariant_violation(kind="balance_mismatch", institution_class="bank")
    telemetry_metrics.record_confidence_tier(tier="high", stage="extraction", count=2)
    telemetry_metrics.record_outbox_dead_letter(event_type="ev", source_pkg="ledger")
    telemetry_metrics.record_market_data_sync_failure(reason="timeout")
    telemetry_metrics.record_storage_sweep_failure(stage="delete")
    telemetry_metrics.record_core_loop_degraded(stage="chat_suggestions", reason="TimeoutError")

    expected_nonzero = {"finance.extraction.confidence_tier": 2}
    for _key, metric_name, _desc in telemetry_metrics._COUNTER_SPECS:
        calls = meter.counters[metric_name].add_calls
        assert len(calls) == 2, f"{metric_name} did not emit zero-priming + value: {calls}"
        assert calls[0][0] == 0 and calls[1][0] == expected_nonzero.get(metric_name, 1)
        assert calls[0][1] == calls[1][1]

    # 3. Verify non-zero low_confidence_proportion points across extraction, classification, and replay.
    meter = _enable_otel(monkeypatch)

    # 3a. Extraction stage via handle_parse_failure (1.0) and _record_extraction_confidence_metrics (0.5).
    stmt = StatementSummary(id=uuid4(), status=BankStatementStatus.PARSING, confidence_score=90, balance_validated=True)
    db = AsyncMock()
    db.get.return_value = stmt
    await statement_parsing.handle_parse_failure(
        stmt,
        db,
        message="parse failed",
        phase="extraction_started",
        error_type="ExtractionError",
    )
    statement_parsing._record_extraction_confidence_metrics(
        [
            StatementSummary(
                id=uuid4(), status=BankStatementStatus.PARSED, confidence_score=92, balance_validated=True
            ),
            StatementSummary(
                id=uuid4(), status=BankStatementStatus.PARSED, confidence_score=50, balance_validated=True
            ),
        ]
    )

    # 3b. Classification stage via _classify_in_phases (1 applied, 1 review, 1 tail, 1 fallback => 0.5).
    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def commit(self):
            return None

    class _FakePlan:
        version = 2
        policy = None
        rows = ()
        to_propose = ()
        prior_answers = ()

        def base_outcomes(self):
            return [
                ClassificationOutcome(atomic_txn_id=uuid4(), disposition="applied", policy_version=2),
                ClassificationOutcome(atomic_txn_id=uuid4(), disposition="review", policy_version=2),
                ClassificationOutcome(atomic_txn_id=uuid4(), disposition="tail", policy_version=2),
                ClassificationOutcome(atomic_txn_id=uuid4(), disposition="fallback", policy_version=2),
            ]

    monkeypatch.setattr(
        statement_classification_run,
        "_plan",
        AsyncMock(return_value=(None, [_FakePlan()], (), None)),
    )
    monkeypatch.setattr(statement_classification_run, "_beat", AsyncMock(return_value=None))
    import src.reconciliation as reconciliation_pkg

    monkeypatch.setattr(reconciliation_pkg, "settle_drafts", AsyncMock(return_value=None))
    await statement_classification_run._classify_in_phases(
        lambda: _FakeSession(),
        uuid4(),
        uuid4(),
        uuid4(),
        statement_classification_run.RunHints(),
        None,
    )

    # 3c. Replay stage via CorrectionLoopService.replay (1 high, 1 low => 0.5).
    svc = correction_loop.CorrectionLoopService()
    monkeypatch.setattr(svc, "build_corpus", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        correction_loop,
        "list_statement_confidence_rows",
        AsyncMock(
            return_value=[
                types.SimpleNamespace(status=BankStatementStatus.PARSED, confidence_score=90, balance_validated=True),
                types.SimpleNamespace(status=BankStatementStatus.PARSED, confidence_score=45, balance_validated=False),
            ]
        ),
    )
    await svc.replay(AsyncMock(), uuid4())

    recorded = meter.histograms["finance.correction_loop.low_confidence_proportion"].record_calls
    assert recorded == [
        (1.0, {"source": "extraction"}),
        (0.5, {"source": "extraction"}),
        (0.5, {"source": "classification"}),
        (0.5, {"source": "replay"}),
    ]
    assert (2, {"tier": "low", "stage": "extraction"}) == (
        sum(
            v
            for v, attrs in meter.counters["finance.extraction.confidence_tier"].add_calls
            if attrs == {"tier": "low", "stage": "extraction"}
        ),
        {"tier": "low", "stage": "extraction"},
    )
    assert (1, {"tier": "high", "stage": "extraction"}) in meter.counters[
        "finance.extraction.confidence_tier"
    ].add_calls
    assert (2, {"tier": "low", "stage": "classification"}) in meter.counters[
        "finance.extraction.confidence_tier"
    ].add_calls
    assert (1, {"tier": "low", "stage": "replay"}) in meter.counters["finance.extraction.confidence_tier"].add_calls
