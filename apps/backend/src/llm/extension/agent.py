"""The one model entry point of the app: an infra2-sdk agent for each call (#3153).

``complete_text`` and ``iterate_text`` are the only functions that call ``create_llm_agent``. The SDK owns the
provider client, the retry of a model error, the redaction of an error, and the telemetry. A caller gives the
call site, the role, the content, and the decoding.

Errors: each failure of the model call leaves as one ``ModelCallFailed`` (``kind``, ``summary``), counted once in
``finance.llm.call.failed``. It does not wrap the errors of its own arguments, ``CancelledError``, or the local
refusals of a test run (a model request that the session forbids), which must reach the test.

A ``thinking`` key or a ``max_tokens`` key in ``extra_body`` is refused: the SDK replaces the first, and the cap has
one place (``DecodingSpec.max_tokens``; ``ZaiModel`` natively sets ``openai_chat_supports_max_completion_tokens=False``).
``complete_text`` waits and asks again when the provider answers "too many requests"; ``iterate_text``, which a person
watches, does not.
The SDK retries a model error before the first byte of the answer: a stream that fails after output has started is not retried.
``DecodingSpec.timeout`` is the timeout of the HTTP client for each read.
"""

from __future__ import annotations

import asyncio
import base64
import random
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import Any, Literal

from infra2_sdk.llm import (
    DecodingSpec,
    create_llm_agent,
    stream_text as _sdk_stream_text,
)
from infra2_sdk.telemetry import redact
from pydantic_ai import BinaryContent, ImageUrl, RunContext, Tool
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelHTTPError,
    ModelOverloadedError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.usage import RunUsage, UsageLimits

import src.config
from src.llm.base.errors import ModelCallFailed, ModelFailureKind
from src.observability import get_logger, record_llm_call_failure, safe_error_message

logger = get_logger(__name__)

#: The waits of one call that the provider answers with "too many requests". A person uploads a pile of files at once,
#: so the calls of one pile compete for the provider's limit; each waits for its turn instead of failing its file.
RATE_LIMIT_WAITS_SECONDS: tuple[float, ...] = (5, 10, 20, 40, 60)

Role = Literal["large", "small", "multimodal"]
Content = str | Sequence[Any]


class CallSite(StrEnum):
    """The name of a model call site. It is the agent name and the telemetry attribute ``infra.llm.call_site``."""

    ADVISOR_CHAT = "advisor.chat"
    EXTRACTION_STATEMENT = "extraction.statement"
    EXTRACTION_PICTURES = "extraction.pictures"
    CSV_COLUMN_MAPPING = "extraction.csv_mapping"
    ACCOUNT_NATURE = "ledger.account_nature"
    BOOK_PAYERS = "book.payers"


_METER: ContextVar[RunUsage | None] = ContextVar("llm_meter", default=None)


@contextmanager
def token_meter() -> Iterator[RunUsage]:
    """Count the tokens that the answers of ``complete_text`` report inside the block, also of its tasks."""
    usage = RunUsage()
    reset = _METER.set(usage)
    try:
        yield usage
    finally:
        _METER.reset(reset)


def _file_part(part: Mapping[str, Any]) -> BinaryContent:
    """Return a ``{"type": "file", "file": {"file_data": "data:<type>;base64,<data>"}}`` part as binary content."""
    try:
        data_uri = str(part["file"]["file_data"])
    except (KeyError, TypeError) as exc:
        raise ValueError("A file part needs file.file_data") from exc
    header, separator, payload = data_uri.partition(",")
    if not separator or not header.startswith("data:") or ";base64" not in header:
        raise ValueError("A file part needs a base64 data URI")
    media_type = header[len("data:") : header.index(";")]
    data = base64.b64decode(payload, validate=True)
    if not media_type or not data:
        raise ValueError("A file part needs a media type and data")
    return BinaryContent(data=data, media_type=media_type)


def _image_part(part: Mapping[str, Any]) -> ImageUrl:
    try:
        return ImageUrl(url=str(part["image_url"]["url"]))
    except (KeyError, TypeError) as exc:
        raise ValueError("An image part needs image_url.url") from exc


def to_user_content(content: Content) -> str | list[Any]:
    """Return the content of one user message as pydantic-ai parts.

    A string stays a string. A part is a string, a pydantic-ai part, or one of the dicts that the media builders
    make: ``{"type": "text", "text": ...}``, ``{"type": "image_url", "image_url": {"url": ...}}`` and
    ``{"type": "file", "file": {"file_data": "data:application/pdf;base64,..."}}``.
    """
    if isinstance(content, str):
        return content
    parts: list[Any] = []
    for part in content:
        if not isinstance(part, Mapping):
            parts.append(part)
        elif part.get("type") == "text":
            parts.append(str(part.get("text", "")))
        elif part.get("type") == "image_url":
            parts.append(_image_part(part))
        elif part.get("type") == "file":
            parts.append(_file_part(part))
        else:
            raise ValueError(f"Unsupported content part: {part.get('type')!r}")
    return parts


def to_message_history(history: Sequence[Mapping[str, Any]]) -> list[ModelMessage]:
    """Return earlier turns, ``{"role": "user" | "assistant", "content": text}``, as pydantic-ai messages.

    The system prompt is not a turn: pass it as ``system``.
    """
    messages: list[ModelMessage] = []
    for turn in history:
        role, text = turn.get("role"), str(turn.get("content", ""))
        if role == "user":
            messages.append(ModelRequest(parts=[UserPromptPart(content=text)]))
        elif role == "assistant":
            messages.append(ModelResponse(parts=[TextPart(content=text)]))
        else:
            raise ValueError(f"Unsupported history role: {role!r}")
    return messages


# The error of a replay for a request that has no recording. It is named, not imported: product code imports no recorder.
_RECORDING_REFUSALS = frozenset({"CannotOverwriteExistingCassetteException"})
_SUMMARY_LIMIT = 300


def model_call_failed(
    call_site: CallSite,
    kind: ModelFailureKind,
    summary: str,
    *,
    error_class: str | None = None,
) -> ModelCallFailed:
    """Count and log one failed model call, and return the error to raise.

    A call site raises the result for a reply that it cannot use (``bad_reply``); the entry point uses it for the
    failures below the SDK. An ``unclassified`` failure is an ERROR: it is an actionable fault. The others are
    expected outcomes of a call to a provider.
    """
    summary = safe_error_message(summary, limit=_SUMMARY_LIMIT)
    record_llm_call_failure(call_site=call_site.value, kind=kind.value)
    log = logger.error if kind is ModelFailureKind.UNCLASSIFIED else logger.warning
    log(
        "Model call failed",
        call_site=call_site.value,
        kind=kind.value,
        error_class=error_class or kind.value,
    )
    return ModelCallFailed(kind, summary, call_site=call_site.value)


def _kind_of(exc: Exception) -> ModelFailureKind:
    """Return the failure kind that the class of an SDK error says."""
    if isinstance(exc, UsageLimitExceeded):
        return ModelFailureKind.USAGE_LIMIT
    if isinstance(exc, UserError):
        return ModelFailureKind.NOT_CONFIGURED
    if isinstance(exc, (ModelRateLimitError, ModelQuotaExceededError)):
        return ModelFailureKind.RATE_LIMIT
    if isinstance(exc, (ModelTimeoutError, ModelRequestTimeout)):
        return ModelFailureKind.TIMEOUT
    if isinstance(exc, (ModelServerError, ModelUnavailableError, ModelOverloadedError, ModelConnectionError)):
        return ModelFailureKind.UNAVAILABLE
    if isinstance(exc, ModelHTTPError):
        status = exc.status_code
        if status == 429:
            return ModelFailureKind.RATE_LIMIT
        return ModelFailureKind.UNAVAILABLE if status >= 500 else ModelFailureKind.REJECTED
    if isinstance(exc, ModelAPIError):
        return ModelFailureKind.REJECTED
    if isinstance(exc, UnexpectedModelBehavior):
        # A reply without text, a reply cut by the token limit or the content filter, a tool call that we never ask
        # for: the provider answered, and the answer has no text. ``ContentFilterError``, ``OutputTokenLimitExceeded``
        # and ``IncompleteToolCall`` are subclasses.
        return ModelFailureKind.BAD_REPLY
    return ModelFailureKind.UNCLASSIFIED


def _is_local_refusal(exc: Exception) -> bool:
    """Return True for the refusals of a test run, which the SDK itself passes through unchanged."""
    if type(exc).__name__ in _RECORDING_REFUSALS:
        return True
    return isinstance(exc, RuntimeError) and "model requests are not allowed" in str(exc).lower()


def _safe_error_summary(exc: Exception) -> str:
    if isinstance(exc, ModelAPIError):
        status = getattr(exc, "status_code", None)
        code = getattr(exc, "provider_error_code", None)
        return f"{type(exc).__name__} (http={'none' if status is None else status}, provider_code={code or 'none'})"
    return type(exc).__name__


def _wrap(call_site: CallSite, exc: Exception) -> Exception:
    if _is_local_refusal(exc):
        return exc
    kind = _kind_of(exc)
    return model_call_failed(call_site, kind, _safe_error_summary(exc), error_class=type(exc).__name__)


def _agent(
    call_site: CallSite,
    role: Role,
    decoding: DecodingSpec,
    extra_body: Mapping[str, Any] | None,
    max_attempts: int,
    model: str | None = None,
    system: str | None = None,
    deps_type: Any = object,
    tools: Sequence[Any] = (),
    toolsets: Sequence[Any] | None = None,
) -> Any:
    body = dict(extra_body or {})
    if "thinking" in body:
        # The SDK replaces a ``thinking`` key of the body: the effort is set by ``DecodingSpec.thinking``.
        raise ValueError("Set thinking with DecodingSpec.thinking, not in extra_body")
    if "max_tokens" in body:
        raise ValueError("Set the cap with DecodingSpec.max_tokens, not in extra_body")
    try:
        settings_for_sdk = src.config.settings.to_llm_settings()
    except ValueError as exc:
        # An empty provider, model or base URL: the same fault as a missing key.
        secret = src.config.settings.ai_api_key
        msg = redact(exc, extra_secrets=(secret,) if secret else ())
        raise model_call_failed(call_site, ModelFailureKind.NOT_CONFIGURED, msg) from exc
    try:
        create_kwargs: dict[str, Any] = {
            "role": role,
            "settings": settings_for_sdk,
            "model": model,
            "instructions": system,
            "decoding": decoding,
            "max_attempts": max_attempts,
            # A reply without text is an error of the call, not a reason for a second request.
            "retries": 0,
            "model_settings": {"extra_body": body} if body else None,
        }
        if deps_type is not object:
            create_kwargs["deps_type"] = deps_type
        if tools:
            create_kwargs["tools"] = tools
        if toolsets is not None:
            create_kwargs["toolsets"] = toolsets
        return create_llm_agent(call_site.value, **create_kwargs)
    except ValueError as exc:
        # The SDK refuses a missing key or an unsupported provider when it builds the model.
        secret = src.config.settings.ai_api_key
        msg = redact(exc, extra_secrets=(secret,) if secret else ())
        raise model_call_failed(call_site, ModelFailureKind.NOT_CONFIGURED, msg) from exc


async def load_model_client() -> bool:
    """Build one agent at process start, so that no request waits for the import of the provider client (#3358).

    The first ``create_llm_agent`` of a process imports the provider packages (646 modules at ``v0.3.24``). An import
    is synchronous: in a coroutine it stops each request of the event loop (7.6 s and 26.5 s on Staging). Returns
    False and builds no agent when the AI key is empty or the model settings are refused; the AI features are then off.
    """
    if not src.config.settings.ai_api_key:
        return False
    try:
        agent = _agent(CallSite.BOOK_PAYERS, "small", DecodingSpec(), None, 1)
        async with agent:
            pass
    except ModelCallFailed:
        return False
    return True


async def complete_text(
    call_site: CallSite,
    role: Role,
    content: Content,
    *,
    decoding: DecodingSpec,
    usage_limits: UsageLimits | None = None,
    extra_body: Mapping[str, Any] | None = None,
    max_attempts: int = 3,
    model: str | None = None,
    system: str | None = None,
    history: Sequence[Mapping[str, Any]] = (),
    deps_type: Any = object,
    deps: Any = None,
    tools: Sequence[Any] = (),
    toolsets: Sequence[Any] | None = None,
) -> str:
    """Send one user message and return the text of the reply.

    ``system`` is the instruction of the call and ``history`` the earlier turns (``{"role", "content"}``).
    The reply is streamed and joined, so ``decoding.timeout`` limits the wait for the next chunk. A failure of the
    call is a ``ModelCallFailed``.
    """
    agent = _agent(
        call_site,
        role,
        decoding,
        extra_body,
        max_attempts,
        model,
        system,
        deps_type=deps_type,
        tools=tools,
        toolsets=toolsets,
    )
    user_content = to_user_content(content)  # an error of our own argument is not a failure of the call
    earlier = to_message_history(history)
    run_kwargs: dict[str, Any] = {"message_history": earlier or None}
    if usage_limits is not None:
        run_kwargs["usage_limits"] = usage_limits
    if deps is not None:
        run_kwargs["deps"] = deps
    waits = iter(RATE_LIMIT_WAITS_SECONDS)
    while True:
        try:
            async with agent:
                async with agent.run_stream(user_content, **run_kwargs) as stream:
                    reply = str(await stream.get_output())
                    if (meter := _METER.get()) is not None:
                        meter.incr(stream.usage)
                    return reply
        except Exception as exc:
            wait = next(waits, None) if isinstance(exc, ModelRateLimitError) else None
            if wait is None:
                raise _wrap(call_site, exc) from exc
        # The random part keeps the calls of files that were uploaded together from asking again at the same instant.
        await asyncio.sleep(wait * random.uniform(1, 2))


async def iterate_text(
    call_site: CallSite,
    role: Role,
    content: Content,
    *,
    decoding: DecodingSpec,
    usage_limits: UsageLimits | None = None,
    extra_body: Mapping[str, Any] | None = None,
    max_attempts: int = 3,
    model: str | None = None,
    system: str | None = None,
    history: Sequence[Mapping[str, Any]] = (),
    deps_type: Any = object,
    deps: Any = None,
    tools: Sequence[Any] = (),
    toolsets: Sequence[Any] | None = None,
) -> AsyncGenerator[str, None]:
    """Stream reply deltas across tasks via ``infra2_sdk.llm.stream_text`` with ``ModelCallFailed`` mapping."""
    agent = _agent(
        call_site,
        role,
        decoding,
        extra_body,
        max_attempts,
        model,
        system,
        deps_type=deps_type,
        tools=tools,
        toolsets=toolsets,
    )
    user_content = to_user_content(content)
    earlier = to_message_history(history)
    run_kwargs: dict[str, Any] = {"message_history": earlier or None}
    if deps is not None:
        run_kwargs["deps"] = deps
    try:
        async with agent:
            async with aclosing(
                _sdk_stream_text(agent, user_content, usage_limits=usage_limits, **run_kwargs)
            ) as pieces:
                async for piece in pieces:
                    yield piece
    except Exception as exc:
        raise _wrap(call_site, exc) from exc


AgentRunContext = RunContext
AgentTool = Tool


__all__ = [
    "AgentRunContext",
    "AgentTool",
    "CallSite",
    "Content",
    "Role",
    "complete_text",
    "iterate_text",
    "model_call_failed",
    "to_message_history",
    "to_user_content",
    "token_meter",
]
