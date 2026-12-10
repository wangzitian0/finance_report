"""Rate-limit and unexpected HTTP 5xx evidence capture for browser E2E reports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_MAX_EVIDENCE_LINES, _MAX_METHOD_LENGTH, _MAX_PATH_LENGTH, _MAX_REQUEST_ID_LENGTH = 5, 16, 240, 64


@dataclass(frozen=True)
class RateLimitHit:
    method: str
    path: str
    status: int = 429
    request_id: str = ""


def _bounded_single_line(value: object, *, limit: int, fallback: str) -> str:
    return (" ".join(str(value).split()) or fallback)[:limit]


def record_rate_limit_response(response: Any, hits: list[RateLimitHit]) -> None:
    status = int(response.status)
    if status != 429 and status < 500:
        return
    headers = getattr(response, "headers", None) or {}
    request_id = ""
    if hasattr(headers, "get"):
        raw_rid = headers.get("x-request-id") or headers.get("X-Request-ID") or ""
        if raw_rid:
            request_id = _bounded_single_line(raw_rid, limit=_MAX_REQUEST_ID_LENGTH, fallback="")
    hits.append(
        RateLimitHit(
            method=_bounded_single_line(
                response.request.method.upper(),
                limit=_MAX_METHOD_LENGTH,
                fallback="UNKNOWN",
            ),
            path=_bounded_single_line(urlsplit(response.url).path, limit=_MAX_PATH_LENGTH, fallback="/"),
            status=status,
            request_id=request_id,
        )
    )


def _format_hit(hit: RateLimitHit) -> str:
    suffix = f" (x-request-id={hit.request_id})" if hit.request_id else ""
    return f"  - HTTP {hit.status} {hit.method} {hit.path}{suffix}"


def fail_report_for_rate_limits(report: Any, hits: list[RateLimitHit]) -> bool:
    if not hits:
        return False
    sections: list[str] = []
    server_errors = [h for h in hits if h.status >= 500]
    rate_limits = [h for h in hits if h.status == 429]
    if server_errors:
        evidence = "\n".join(_format_hit(h) for h in server_errors[:_MAX_EVIDENCE_LINES])
        if (remaining := len(server_errors) - _MAX_EVIDENCE_LINES) > 0:
            evidence += f"\n  - {remaining} additional HTTP >=500 response(s)"
        sections.append(
            f"E2E_SERVER_ERROR: the browser received HTTP >= 500 response(s).\n{evidence}"
        )
    if rate_limits:
        evidence = "\n".join(_format_hit(h) for h in rate_limits[:_MAX_EVIDENCE_LINES])
        if (remaining := len(rate_limits) - _MAX_EVIDENCE_LINES) > 0:
            evidence += f"\n  - {remaining} additional HTTP 429 response(s)"
        sections.append(
            f"E2E_RATE_LIMIT_EXHAUSTED: the browser received HTTP 429; the journey result is not trustworthy.\n{evidence}"
        )
    diagnostic = "\n\n".join(sections)
    report.longrepr = f"{report.longrepr}\n\n{diagnostic}" if report.longrepr is not None else diagnostic
    report.outcome = "failed"
    return True


__all__ = ["RateLimitHit", "fail_report_for_rate_limits", "record_rate_limit_response"]
