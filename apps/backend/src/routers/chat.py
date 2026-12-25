"""Chat API router for the AI advisor."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from src.advisor import (
    AIAdvisorService,
    ChatMessageRole,
    ChatSessionStatus,
    detect_language,
    get_active_chat_session_with_messages,
    list_chat_sessions_with_previews,
    redact_sensitive,
    soft_delete_chat_session,
)
from src.identity import get_effective_base_currency
from src.database import get_session_maker
from src.deps import Ctx, CurrentUserId, ReadCtx
from src.observability import get_logger, record_core_loop_degraded
from src.platform import (
    DomainError,
    ResourceNotFoundError,
)
from src.schemas.chat import (
    ChatHistoryResponse,
    ChatMessagePreview,
    ChatMessageResponse,
    ChatRequest,
    ChatResponseMetadata,
    ChatSessionResponse,
    ChatSuggestionsResponse,
)
from src.schemas.streaming import ChatStreamEnvelope

router = APIRouter(prefix="/chat", tags=["chat"])
logger = get_logger(__name__)
SUGGESTIONS_CONTEXT_TIMEOUT_SECONDS = 5.0
SSE_HEARTBEAT_INTERVAL_SECONDS = 15.0


def _sse_frame(event: str, payload: Mapping[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(dict(payload), ensure_ascii=False)}\n\n".encode()


_SUGGESTIONS = {
    "en": [
        "What are my expenses this month?",
        "What is my current net worth?",
        "Which categories grew the most this month?",
        "What money still has no category?",
        "Any unusual spending trends?",
    ],
    "zh": [
        "\u8fd9\u4e2a\u6708\u6211\u7684\u652f\u51fa\u662f\u591a\u5c11\uff1f",
        "\u6211\u7684\u51c0\u8d44\u4ea7\u662f\u591a\u5c11\uff1f",
        "\u54ea\u4e9b\u652f\u51fa\u7c7b\u522b\u589e\u957f\u6700\u591a\uff1f",
        "\u8fd8\u6709\u54ea\u4e9b\u94b1\u6ca1\u6709\u5206\u7c7b\uff1f",
        "\u6709\u6ca1\u6709\u5f02\u5e38\u7684\u6d88\u8d39\u8d8b\u52bf\uff1f",
    ],
}


def _session_dto(
    session: Any,
    *,
    message_count: int,
    last_preview: ChatMessagePreview | None,
    messages: list[ChatMessageResponse],
) -> ChatSessionResponse:
    return ChatSessionResponse(
        id=session.id,
        title=session.title,
        status=ChatSessionStatus(session.status.value),
        created_at=session.created_at,
        updated_at=session.updated_at,
        last_active_at=session.last_active_at,
        message_count=message_count,
        last_message=last_preview,
        messages=messages,
    )


@router.post(
    "",
    response_class=StreamingResponse,
    responses={200: {"description": "SSE stream of assistant response chunks.", "content": {"text/event-stream": {}}}},
)
async def chat_message(payload: ChatRequest, *, user_id: CurrentUserId) -> StreamingResponse:
    """Send a chat message and stream the AI response."""
    service = AIAdvisorService()
    redacted_message = redact_sensitive(payload.message)
    maker = get_session_maker()
    async with maker() as setup_db, setup_db.begin():
        base_currency = await get_effective_base_currency(setup_db, user_id=user_id)
        stream = await service.chat_stream(
            setup_db,
            user_id,
            redacted_message,
            payload.session_id,
            base_currency=base_currency,
            session_maker=maker,
        )
    stream_iter = aiter(stream.stream)
    raw_metadata = getattr(stream, "metadata", None)
    advisor_metadata = (
        raw_metadata
        if isinstance(raw_metadata, ChatResponseMetadata)
        else ChatResponseMetadata.model_validate(raw_metadata)
        if isinstance(raw_metadata, dict)
        else None
    )
    envelope = ChatStreamEnvelope(
        session_id=stream.session_id,
        model_name=stream.model_name,
        advisor_metadata=advisor_metadata,
    )
    meta_payload: dict[str, Any] = {"session_id": str(stream.session_id)}
    if stream.model_name:
        meta_payload["model_name"] = stream.model_name
    if advisor_metadata is not None and (advisor_metadata.citations or advisor_metadata.actions):
        meta_payload["advisor_metadata"] = advisor_metadata.model_dump(mode="json")

    async def event_stream() -> AsyncIterator[bytes]:
        first_task: asyncio.Task[Any] | None = None
        try:
            # Flush SSE headers and keepalive before awaiting slow thinking="high" first token.
            yield b": ping\n\n"
            yield _sse_frame("meta", meta_payload)
            first_task = asyncio.create_task(anext(stream_iter, None))
            while not first_task.done():
                done_set, _ = await asyncio.wait({first_task}, timeout=SSE_HEARTBEAT_INTERVAL_SECONDS)
                if not done_set:
                    yield b": ping\n\n"
            first_chunk = first_task.result()
            if first_chunk is None or not str(first_chunk).strip():
                yield _sse_frame("error", {"error": "AI service temporarily unavailable."})
                return
            yield _sse_frame("delta", {"text": str(first_chunk)})
            async for chunk in stream_iter:
                yield _sse_frame("delta", {"text": str(chunk)})
            yield _sse_frame("done", {})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - map stream failures to structured SSE error frame
            yield _sse_frame("error", {"error": "AI service temporarily unavailable."})
        finally:
            if first_task is not None and not first_task.done():
                first_task.cancel()
                with suppress(BaseException):
                    await first_task
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                with suppress(Exception):
                    await aclose()

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **envelope.to_headers()}
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


@router.get("/history", response_model=ChatHistoryResponse)
async def chat_history(
    session_id: UUID | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    offset: Annotated[int, Query(ge=0)] = 0,
    *,
    ctx: ReadCtx,
) -> ChatHistoryResponse:
    """Retrieve chat session history."""
    db, user_id = ctx.db, ctx.user_id
    if session_id:
        found = await get_active_chat_session_with_messages(
            db, user_id=user_id, session_id=session_id, load_messages=(offset == 0)
        )
        if not found:
            raise ResourceNotFoundError("Chat session not found")
        session, messages = found
        if offset > 0:
            return ChatHistoryResponse(sessions=[])
        msg_dtos = [ChatMessageResponse.model_validate(msg) for msg in messages]
        last = msg_dtos[-1] if msg_dtos else None
        preview = ChatMessagePreview(role=last.role, content=last.content, created_at=last.created_at) if last else None
        return ChatHistoryResponse(
            sessions=[_session_dto(session, message_count=len(msg_dtos), last_preview=preview, messages=msg_dtos)]
        )

    session_rows = await list_chat_sessions_with_previews(db, user_id=user_id, offset=offset, limit=limit)
    if not session_rows:
        return ChatHistoryResponse(sessions=[])

    sessions = []
    for chat_session, msg_count, last_obj in session_rows:
        preview = (
            ChatMessagePreview(
                role=ChatMessageRole(last_obj.role.value),
                content=last_obj.content,
                created_at=last_obj.created_at,
            )
            if last_obj
            else None
        )
        sessions.append(_session_dto(chat_session, message_count=msg_count, last_preview=preview, messages=[]))
    return ChatHistoryResponse(sessions=sessions)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(session_id: UUID, *, ctx: Ctx) -> None:
    """Soft-delete a chat session."""
    await soft_delete_chat_session(ctx.db, session_id, ctx.user_id)


@router.get("/suggestions", response_model=ChatSuggestionsResponse)
async def suggestions(
    language: str | None = Query(default=None, pattern="^(en|zh)$"),
    message: str | None = Query(default=None, max_length=4000),
    include_structured: Annotated[
        bool,
        Query(
            description=(
                "Include source-cited Advisor Brief suggestions. Defaults to false so the base "
                "suggestion list stays lightweight."
            ),
        ),
    ] = False,
    *,
    ctx: ReadCtx,
) -> ChatSuggestionsResponse:
    """Return a suggested question list for the chat UI."""
    resolved = language or (detect_language(message) if message else "en")
    structured: list[Any] = []
    degraded = False
    degraded_reason: str | None = None
    if include_structured and ctx.db is not None and ctx.user_id is not None:
        try:
            base_currency = await ctx.get_base_currency()
            structured = await asyncio.wait_for(
                AIAdvisorService().get_advisor_suggestions(ctx.db, ctx.user_id, base_currency=base_currency),
                timeout=SUGGESTIONS_CONTEXT_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            degraded = True
            degraded_reason = "TimeoutError"
            record_core_loop_degraded(stage="chat_suggestions", reason="TimeoutError")
            logger.warning(
                "Timed out loading structured chat suggestions; serving static fallback",
                timeout_seconds=SUGGESTIONS_CONTEXT_TIMEOUT_SECONDS,
                error=str(exc),
            )
        except (DomainError, SQLAlchemyError) as exc:
            degraded = True
            degraded_reason = type(exc).__name__
            record_core_loop_degraded(stage="chat_suggestions", reason=type(exc).__name__)
            logger.warning(
                "Failed to load structured chat suggestions; serving static fallback",
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return ChatSuggestionsResponse(
        suggestions=_SUGGESTIONS["zh" if resolved == "zh" else "en"],
        structured_suggestions=structured,
        degraded=degraded,
        degraded_reason=degraded_reason,
    )
