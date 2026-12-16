"""Stdlib structured log capture helper for backend tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import logging
from typing import Any

_STD_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "otelSpanID",
    "otelTraceID",
    "otelServiceName",
    "otelTraceSampled",
}


@contextmanager
def capture_structured_logs() -> Iterator[list[dict[str, Any]]]:
    """Capture stdlib LogRecord emissions in structured dict format matching runtime logs."""
    records: list[dict[str, Any]] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            from infra2_sdk._core import merged_log_context

            from src.observability.audit import safe_log_fields

            entry: dict[str, Any] = {
                "event": record.getMessage(),
                "log_level": record.levelname.lower(),
            }
            if active_ctx := merged_log_context():
                entry.update(safe_log_fields(active_ctx))
            for key, value in record.__dict__.items():
                if key in _STD_RECORD_ATTRS or key.startswith("_"):
                    continue
                normalized = (
                    key.removeprefix("field_")
                    if key.startswith("field_") and key.removeprefix("field_") in _STD_RECORD_ATTRS
                    else key
                )
                entry[normalized] = value
            records.append(entry)

    root = logging.getLogger()
    handler = _CaptureHandler(logging.NOTSET)
    previous_level = root.level
    if previous_level == logging.NOTSET or previous_level > logging.DEBUG:
        root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)
