"""Shared fast-fail gate when scheduled_audit AI provider connectivity hits HTTP 429."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RATE_LIMIT_SENTINEL_NAME = "ai_provider_rate_limited.json"
DEFAULT_ERROR_CODE = "provider_rate_limited"
TIMEOUT_ERROR_CODE = "provider_timeout"


def is_timeout_error_text(text: str) -> bool:
    """Return True when an error snippet indicates an upstream provider timeout."""
    lower = (text or "").lower()
    return any(marker in lower for marker in ("readtimeout", "timeoutexception", "timed out", "provider_timeout"))


def rate_limit_sentinel_path(artifacts_dir: str | Path | None = None) -> Path | None:
    """Return the sentinel file path under HOOK_ARTIFACTS_DIR, or None when unset."""
    raw = str(artifacts_dir) if artifacts_dir is not None else os.environ.get("HOOK_ARTIFACTS_DIR", "")
    cleaned = raw.strip()
    if not cleaned:
        return None
    return Path(cleaned) / RATE_LIMIT_SENTINEL_NAME


def is_rate_limit_text(text: str) -> bool:
    """Return True when an error/response snippet indicates upstream HTTP 429 rate limiting."""
    lower = (text or "").lower()
    return any(
        marker in lower
        for marker in (
            "provider_rate_limited",
            "rate_limit",
            "rate limit",
            "usage_limit",
            "429",
            "too many requests",
        )
    )


def is_rate_limit_response(status_code: int, body: str = "") -> bool:
    """Return True when an HTTP probe returned 429 or a rate-limited error payload."""
    if status_code == 429:
        return True
    return status_code != 200 and is_rate_limit_text(body)


def clear_provider_rate_limit(artifacts_dir: str | Path | None = None) -> None:
    """Remove any stale rate-limit sentinel before running a fresh connectivity probe."""
    path = rate_limit_sentinel_path(artifacts_dir)
    if path is not None:
        path.unlink(missing_ok=True)


def record_provider_rate_limit(
    detail: str,
    *,
    status_code: int = 429,
    error_code: str = DEFAULT_ERROR_CODE,
    artifacts_dir: str | Path | None = None,
) -> Path | None:
    """Atomically write the HTTP 429 rate-limit sentinel into HOOK_ARTIFACTS_DIR."""
    path = rate_limit_sentinel_path(artifacts_dir)
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "error_code": error_code,
        "status_code": status_code,
        "detail": (detail or "")[:500],
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def read_provider_rate_limit(artifacts_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Return the recorded rate-limit payload if present and valid JSON, else None."""
    path = rate_limit_sentinel_path(artifacts_dir)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(data) if isinstance(data, dict) else None
