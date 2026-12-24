"""TraceRecord emission and persistence adapters."""

from src.audit.extension.trace_emitter import TraceEmitter

try:
    from src.audit.extension.trace_decision_projection import (
        current_authoritative_trace_decision_projection,
        current_authoritative_trace_decisions,
        shared_current_authority,
        trace_decision_projection,
    )
    from src.audit.extension.trace_repository import (
        SqlTraceRecordRepository,
        TraceRecordPersistenceError,
    )
except ModuleNotFoundError as exc:
    if not (exc.name and exc.name.startswith("sqlalchemy")):
        raise
    SqlTraceRecordRepository = None  # type: ignore[assignment,misc]
    TraceRecordPersistenceError = None  # type: ignore[assignment,misc]
    current_authoritative_trace_decision_projection = None  # type: ignore[assignment]
    current_authoritative_trace_decisions = None  # type: ignore[assignment]
    shared_current_authority = None  # type: ignore[assignment]
    trace_decision_projection = None  # type: ignore[assignment]

__all__ = [
    "SqlTraceRecordRepository",
    "TraceEmitter",
    "TraceRecordPersistenceError",
    "current_authoritative_trace_decision_projection",
    "current_authoritative_trace_decisions",
    "shared_current_authority",
    "trace_decision_projection",
]
