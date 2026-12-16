"""OpenTelemetry metrics wiring for backend runtime signals."""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

import src.config
from src.observability import get_logger
from src.observability.audit import safe_error_message

settings = src.config.settings

_metrics_export_active = False
_meter: Any | None = None
_instruments: dict[str, Any] = {}
_async_parse_in_flight = 0
_prime_new_series = False
_primed_series: set[tuple[str, frozenset[tuple[str, str]]]] = set()
_db_pool_observer: Callable[[], dict[str, int]] | None = None
logger = get_logger(__name__)

_COUNTER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("statement_parse_outcome", "finance.statement_parse.outcome", "Statement parse outcomes."),
    (
        "statement_classification_outcome",
        "finance.statement_classification.outcome",
        "Outcomes of the classification pass that runs after a statement is parsed.",
    ),
    ("reconciliation_match_outcome", "finance.reconciliation.match.outcome", "Reconciliation match outcomes."),
    ("rate_limit_rejected", "finance.rate_limit.rejected", "Rate-limit rejections by low-cardinality scope."),
    (
        "llm_call_failed",
        "finance.llm.call.failed",
        "Model calls that did not give a usable answer, by call site and failure kind.",
    ),
    ("async_parse_failure", "finance.async_parse.failure", "Async statement parse task failures."),
    (
        "financial_invariant_violation",
        "finance.invariant.violation",
        "Financial-invariant violations detected during statement parsing.",
    ),
    (
        "confidence_tier_count",
        "finance.extraction.confidence_tier",
        "Non-retired statements and classification runs counted by confidence tier.",
    ),
    (
        "outbox_dead_letter",
        "finance.outbox.dead_letter",
        "Outbox events moved to failed dead-letter state after exhausting retries.",
    ),
    (
        "market_data_sync_failure",
        "finance.market_data.sync_failure",
        "Scheduled or manual market-data synchronization failures.",
    ),
    (
        "storage_sweep_failure",
        "finance.storage_sweep.failure",
        "Orphaned S3 storage sweep failures.",
    ),
    (
        "core_loop_degraded",
        "finance.core_loop.degraded",
        "Degraded fallback or read-error events across the core statement-to-advisor loop.",
    ),
)

_HISTOGRAM_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "low_confidence_proportion",
        "finance.correction_loop.low_confidence_proportion",
        "Fraction of low-confidence items observed in extraction, classification, and correction-loop replay.",
    ),
)
_HISTOGRAM_UNITS: dict[str, str] = {
    "low_confidence_proportion": "1",
}

CORE_LOOP_DEGRADED_STAGES = (
    "advisor_report_readiness",
    "advisor_workflow_status",
    "advisor_market_data_status",
    "advisor_portfolio_summary",
    "chat_suggestions",
    "reconciliation_transfer_pairing",
)

CONFIDENCE_TIERS = ("high", "medium", "low")
CONFIDENCE_STAGES = ("extraction", "classification", "replay")
LOW_CONFIDENCE_SOURCES = ("replay", "extraction", "classification")

INVARIANT_VIOLATION_KINDS = (
    "balance_mismatch",
    "per_currency_nav",
    "per_currency_balance",
    "chain_break",
    "dedup_within_doc_collapse",
    "caliber_discrepancy",
    "closing_balance_not_in_source",
    "opening_balance_not_in_source",
)
INVARIANT_INSTITUTION_CLASSES = ("bank", "brokerage", "unknown")


def mark_metrics_export_active(active: bool = True) -> None:
    global _metrics_export_active
    _metrics_export_active = active


def flush_otel_metrics(timeout_millis: int = 10000) -> None:
    bounded_timeout = max(1, min(int(timeout_millis), 30000))
    try:
        from opentelemetry import metrics

        provider = metrics.get_meter_provider()
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            force_flush(bounded_timeout)
    # OpenTelemetry MeterProvider.force_flush raises bare Exception if any reader fails to collect.
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("OTEL metric flush failed", exc_info=True)


def enable_series_priming(enabled: bool = True) -> None:
    global _prime_new_series
    _prime_new_series = enabled


def _add_counter(name: str, counter: Any, attributes: dict[str, str], *, value: int = 1) -> None:
    if _prime_new_series:
        key = (name, frozenset(attributes.items()))
        if key not in _primed_series:
            _primed_series.add(key)
            counter.add(0, attributes)
            flush_otel_metrics(timeout_millis=2000)
    counter.add(value, attributes)


def _clear_metrics_state() -> None:
    global _meter
    _primed_series.clear()
    enable_series_priming(False)
    _meter = None
    _instruments.clear()
    mark_metrics_export_active(False)


def is_metrics_export_active() -> bool:
    return _metrics_export_active


def configure_otel_metrics() -> None:
    """Bind app counters/gauges to the SDK-configured global OpenTelemetry meter provider."""
    global _meter
    sdk_disabled = os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true"
    metrics_disabled = os.getenv("OTEL_METRICS_EXPORTER", "").strip().lower() == "none"
    if not settings.otel_exporter_otlp_endpoint or sdk_disabled or metrics_disabled:
        _clear_metrics_state()
        return
    try:
        from opentelemetry import metrics
    except (ImportError, AttributeError, RuntimeError):  # pragma: no cover
        logging.getLogger(__name__).warning("OTEL metrics API not available", exc_info=True)
        _clear_metrics_state()
        return

    _meter = metrics.get_meter("finance-report-backend")
    _create_instruments(_meter)
    mark_metrics_export_active(True)


def _create_instruments(meter: Any) -> None:
    for key, metric_name, desc in _COUNTER_SPECS:
        _instruments[key] = meter.create_counter(metric_name, unit="1", description=desc)
    for key, metric_name, desc in _HISTOGRAM_SPECS:
        _instruments[key] = meter.create_histogram(metric_name, unit=_HISTOGRAM_UNITS.get(key, "ms"), description=desc)
    for metric_name, cb, desc in (
        ("finance.async_parse.in_flight", _observe_async_parse_in_flight, "In-flight async statement parse tasks."),
        ("db.pool.size", _observe_db_pool_size, "SQLAlchemy DB pool size."),
        ("db.pool.checkedout", _observe_db_pool_checkedout, "SQLAlchemy DB pool checked-out connections."),
        ("db.pool.overflow", _observe_db_pool_overflow, "SQLAlchemy DB pool overflow connections."),
    ):
        meter.create_observable_gauge(metric_name, callbacks=[cb], unit="1", description=desc)


def _observation(value: int | float, attributes: dict[str, str] | None = None) -> Any:
    try:
        from opentelemetry.metrics import Observation

        return Observation(value, attributes or {})
    except (ImportError, AttributeError, TypeError, ValueError):  # pragma: no cover
        return (value, attributes or {})


def _observe_async_parse_in_flight(_options: object | None = None) -> list[Any]:
    return [_observation(_async_parse_in_flight)]


def set_async_parse_in_flight(count: int) -> None:
    global _async_parse_in_flight
    _async_parse_in_flight = max(0, count)


def increment_async_parse_in_flight(delta: int = 1) -> None:
    set_async_parse_in_flight(_async_parse_in_flight + delta)


def record_async_parse_failure(*, error_type: str, task_name: str = "statement_parse") -> None:
    if (counter := _instruments.get("async_parse_failure")) is not None:
        _add_counter("async_parse_failure", counter, {"task": task_name, "error_type": error_type})


async def run_with_async_parse_tracking(
    awaitable: Awaitable[Any],
    *,
    statement_id: object | None = None,
    request_id: str | None = None,
    task_name: str = "statement_parse",
) -> None:
    increment_async_parse_in_flight(1)
    try:
        await awaitable
    except Exception as exc:
        error_type = type(exc).__name__
        record_async_parse_failure(error_type=error_type, task_name=task_name)
        logger.exception(
            "statement.parse.async_task.failed",
            audit_event="statement.parse.async_task.failed",
            statement_id=str(statement_id) if statement_id is not None else None,
            request_id=request_id,
            task_name=task_name,
            error_type=error_type,
            safe_error_message=safe_error_message(str(exc)),
        )
        raise
    finally:
        increment_async_parse_in_flight(-1)


def set_db_pool_observer(observer: Callable[[], dict[str, int]] | None) -> None:
    global _db_pool_observer
    _db_pool_observer = observer


def configure_database_pool_metrics(async_engine: Any) -> None:
    pool = getattr(getattr(async_engine, "sync_engine", async_engine), "pool", None)
    if pool is None:
        set_db_pool_observer(None)
        return
    set_db_pool_observer(lambda: {k: _pool_stat(pool, k) for k in ("size", "checkedout", "overflow")})


def _pool_stat(pool: Any, name: str) -> int:
    value = getattr(pool, name, 0)
    try:
        return max(0, int((value() if callable(value) else value) or 0))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 0


def _db_pool_values() -> dict[str, int]:
    return _db_pool_observer() if _db_pool_observer is not None else {"size": 0, "checkedout": 0, "overflow": 0}


def _observe_db_pool_size(_options: object | None = None) -> list[Any]:
    return [_observation(_db_pool_values().get("size", 0))]


def _observe_db_pool_checkedout(_options: object | None = None) -> list[Any]:
    return [_observation(_db_pool_values().get("checkedout", 0))]


def _observe_db_pool_overflow(_options: object | None = None) -> list[Any]:
    return [_observation(_db_pool_values().get("overflow", 0))]


def record_statement_parse_outcome(*, outcome: str, parser: str = "default") -> None:
    if (counter := _instruments.get("statement_parse_outcome")) is not None:
        _add_counter("statement_parse_outcome", counter, {"outcome": outcome, "parser": parser})


def record_statement_classification_outcome(*, outcome: str) -> None:
    if (counter := _instruments.get("statement_classification_outcome")) is not None:
        _add_counter("statement_classification_outcome", counter, {"outcome": outcome})


def record_reconciliation_match_outcome(*, outcome: str) -> None:
    if (counter := _instruments.get("reconciliation_match_outcome")) is not None:
        _add_counter("reconciliation_match_outcome", counter, {"outcome": outcome})


def record_llm_call_failure(*, call_site: str, kind: str) -> None:
    """Count one failed model call. The entry point records it once, whatever the call site does with the failure."""
    if (counter := _instruments.get("llm_call_failed")) is not None:
        _add_counter("llm_call_failed", counter, {"call_site": call_site, "kind": kind})


def record_rate_limit_rejected(*, scope: str) -> None:
    if (counter := _instruments.get("rate_limit_rejected")) is not None:
        _add_counter("rate_limit_rejected", counter, {"scope": scope})


def record_outbox_dead_letter(*, event_type: str, source_pkg: str) -> None:
    if (counter := _instruments.get("outbox_dead_letter")) is not None:
        _add_counter("outbox_dead_letter", counter, {"event_type": event_type, "source_pkg": source_pkg})


def record_market_data_sync_failure(*, reason: str) -> None:
    if (counter := _instruments.get("market_data_sync_failure")) is not None:
        _add_counter("market_data_sync_failure", counter, {"reason": reason})


def record_storage_sweep_failure(*, stage: str) -> None:
    if (counter := _instruments.get("storage_sweep_failure")) is not None:
        _add_counter("storage_sweep_failure", counter, {"stage": stage})


def record_financial_invariant_violation(*, kind: str, institution_class: str = "unknown") -> None:
    if kind not in INVARIANT_VIOLATION_KINDS:
        logger.warning(
            "Ignoring financial-invariant violation with unknown kind",
            kind=kind,
            valid_kinds=list(INVARIANT_VIOLATION_KINDS),
        )
        return
    safe_class = institution_class if institution_class in INVARIANT_INSTITUTION_CLASSES else "unknown"
    if (counter := _instruments.get("financial_invariant_violation")) is not None:
        _add_counter("financial_invariant_violation", counter, {"kind": kind, "institution_class": safe_class})


def record_confidence_tier(*, tier: str, stage: str, count: int = 1) -> None:
    """Emit bounded-cardinality confidence tier counts for extraction, classification, and replay."""
    if tier not in CONFIDENCE_TIERS or stage not in CONFIDENCE_STAGES or count <= 0:
        return
    if (counter := _instruments.get("confidence_tier_count")) is not None:
        _add_counter("confidence_tier_count", counter, {"tier": tier, "stage": stage}, value=count)


def record_low_confidence_proportion(*, proportion: float, source: str = "replay") -> None:
    """Record the bounded [0, 1] low-confidence proportion into OTEL histogram telemetry."""
    if source not in LOW_CONFIDENCE_SOURCES:
        return
    clamped = max(0.0, min(1.0, float(proportion)))
    if (histogram := _instruments.get("low_confidence_proportion")) is not None:
        histogram.record(clamped, {"source": source})


def record_core_loop_degraded(*, stage: str, reason: str) -> None:
    """Count degraded core-loop boundary fallbacks or read errors with low-cardinality labels."""
    if stage not in CORE_LOOP_DEGRADED_STAGES:
        logger.warning(
            "Ignoring core-loop degraded event with unknown stage",
            stage=stage,
            valid_stages=list(CORE_LOOP_DEGRADED_STAGES),
        )
        return
    if (counter := _instruments.get("core_loop_degraded")) is not None:
        _add_counter("core_loop_degraded", counter, {"stage": stage, "reason": reason})
