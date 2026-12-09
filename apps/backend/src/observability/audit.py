"""Structured audit/security logging helpers with PII and secret redaction.

The shared, non-identity logging surface of the ``observability`` package: bounded
one-line error summaries, risky-field redaction, and stable audit-event emitters
for financial mutations and security warnings. Identity's request-context binding
(``bind_authenticated_user_context``) lives in the ``identity`` package
(``src.identity.extension.observability``, #1428).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
import re
from typing import Any
from uuid import UUID, uuid4

from infra2_sdk.telemetry import current_request_id as _sdk_request_id, redact as _sdk_redact

from src.observability.pii_redaction import detect_pii

_LOG_CONTEXT_VAR: ContextVar[dict[str, Any] | None] = ContextVar("finance_report_log_context", default=None)

_CREDENTIAL_CODE_RE = re.compile(r"(?i)(\b(?:pin(?:\s+code)?|otp|cvv2?|cvc2?)\b(?:\s*(?:is|=|:)\s*|\s+))\d{3,8}\b")
_CREDENTIAL_PROSE_SECRET_RE = re.compile(
    r"(?i)(\b(?:password|passcode|passphrase|passwd|api[-_]?key)\b\s*(?:is|=|:)\s*)\S+"
)
_CREDENTIAL_SK_UNDERSCORE_RE = re.compile(r"\bsk_[A-Za-z0-9_-]{8,}\b")

RISKY_LOG_FIELD_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "cookies",
        "api_key",
        "token",
        "secret",
        "password",
        "prompt",
        "raw_prompt",
        "raw_response",
        "response_body",
        "error_body",
        "provider_body",
        "provider_response",
    }
)
MAX_SAFE_ERROR_CHARS = 300


def bind_log_context_vars(**fields: Any) -> dict[str, Any]:
    """Bind request/user context fields into task-local stdlib logging context."""
    current = dict(_LOG_CONTEXT_VAR.get() or {})
    for key, value in fields.items():
        if value is not None:
            current[key] = value
    _LOG_CONTEXT_VAR.set(current)
    return dict(current)


def get_log_context_vars() -> dict[str, Any]:
    """Return active task-local log context combined with SDK request_id when bound."""
    ctx = dict(_LOG_CONTEXT_VAR.get() or {})
    if "request_id" not in ctx and (rid := _sdk_request_id()):
        ctx["request_id"] = str(rid)
    return ctx


def clear_log_context_vars() -> None:
    """Clear task-local log context fields."""
    _LOG_CONTEXT_VAR.set(None)


def _redact_credentials(text: str) -> str:
    redacted = _sdk_redact(text)
    redacted = _CREDENTIAL_CODE_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _CREDENTIAL_PROSE_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    return _CREDENTIAL_SK_UNDERSCORE_RE.sub("[REDACTED]", redacted)


def _redact_detected_pii(text: str) -> str:
    matches = detect_pii(text)
    if not matches:
        return text

    redacted = text
    for match in sorted(matches, key=lambda item: item.start, reverse=True):
        label = f"[{match.pii_type.value.upper()}]"
        redacted = redacted[: match.start] + label + redacted[match.end :]
    return redacted


def redact_log_text(text: str) -> str:
    """Redact credentials, bearer tokens, API keys, and Singapore PII from log text."""
    return _redact_detected_pii(_redact_credentials(text))


def current_request_id() -> str | None:
    value = _sdk_request_id()
    if value:
        return str(value)
    bound = (_LOG_CONTEXT_VAR.get() or {}).get("request_id")
    return str(bound) if bound else None


def ensure_request_id() -> str:
    """Return the bound request id, creating and binding one when absent."""
    value = current_request_id()
    if value is not None:
        return value
    generated = str(uuid4())
    bind_log_context_vars(request_id=generated)
    return generated


def safe_error_message(message: object, *, limit: int = MAX_SAFE_ERROR_CHARS) -> str:
    """Return a one-line bounded error summary that is safe for logs."""
    text = redact_log_text(" ".join(str(message).split()))
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def safe_log_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return log fields with risky raw body/secret keys redacted."""
    safe: dict[str, Any] = {}
    for key, value in fields.items():
        normalized = key.lower()
        if normalized in RISKY_LOG_FIELD_NAMES:
            safe[key] = "[REDACTED]"
        elif isinstance(value, Mapping):
            safe[key] = safe_log_fields(value)
        else:
            safe[key] = value
    return safe


def log_financial_mutation(
    logger: Any,
    event: str,
    *,
    user_id: UUID | str,
    action: str,
    resource_type: str,
    resource_id: UUID | str,
    **fields: Any,
) -> None:
    """Emit one financial mutation audit event with stable common fields."""
    logger.info(
        event,
        **safe_log_fields(
            {
                "audit_event": event,
                "user_id": str(user_id),
                "request_id": current_request_id(),
                "action": action,
                "resource_type": resource_type,
                "resource_id": str(resource_id),
                **fields,
            }
        ),
    )


def log_security_warning(
    logger: Any,
    event: str,
    *,
    reason: str,
    user_id: UUID | str | None = None,
    client_ip: str | None = None,
    **fields: Any,
) -> None:
    """Emit one security-relevant warning without raw credentials or payloads."""
    payload: dict[str, Any] = {
        "audit_event": event,
        "request_id": current_request_id(),
        "reason": reason,
    }
    if user_id is not None:
        payload["user_id"] = str(user_id)
    if client_ip is not None:
        payload["client_ip"] = client_ip
    payload.update(fields)
    logger.warning(event, **safe_log_fields(payload))
