"""Unit tests for POST /chat SSE framing via infra2_sdk.service.sse_response."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.advisor import ChatResponseMetadata, ChatStream
from src.llm import ModelFailureKind
from src.llm.extension.agent import CallSite, model_call_failed
from src.routers import chat as chat_router
from src.schemas.chat import ChatRequest

pytestmark = pytest.mark.no_db


def _patch_setup_db(monkeypatch: pytest.MonkeyPatch, base_currency: str = "SGD") -> None:
    tx_cm = AsyncMock()
    tx_cm.__aenter__.return_value = None
    tx_cm.__aexit__.return_value = False
    session = AsyncMock()
    session.begin = MagicMock(return_value=tx_cm)
    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = False
    monkeypatch.setattr(chat_router, "get_session_maker", lambda: (lambda: cm))
    monkeypatch.setattr(chat_router, "get_effective_base_currency", AsyncMock(return_value=base_currency))


async def _collect_body(response) -> str:
    chunks: list[str] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))
    return "".join(chunks)


def _parse_sse(raw: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    for frame in raw.strip().split("\n\n"):
        if not frame.strip():
            continue
        ev = "message"
        data_lines: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            continue
        events.append((ev, json.loads("\n".join(data_lines))))
    return events


async def test_chat_message_emits_sse_frames_and_envelope_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_setup_db(monkeypatch)
    sid = uuid4()

    async def _gen():
        yield "Hello "
        yield "world"

    fake_stream = ChatStream(
        session_id=sid,
        stream=_gen(),
        model_name="glm-5.3-flash",
        cached=False,
        metadata=ChatResponseMetadata(),
    )
    service_instance = MagicMock()
    service_instance.chat_stream = AsyncMock(return_value=fake_stream)
    monkeypatch.setattr(chat_router, "AIAdvisorService", lambda: service_instance)

    response = await chat_router.chat_message(ChatRequest(message="Hi"), user_id=uuid4())
    assert response.status_code == 200
    assert response.media_type == "text/event-stream"
    assert response.headers["x-session-id"] == str(sid)
    assert response.headers["x-model-name"] == "glm-5.3-flash"
    assert response.headers["x-accel-buffering"] == "no"

    raw = await _collect_body(response)
    events = _parse_sse(raw)
    assert events[0] == ("meta", {"session_id": str(sid), "model_name": "glm-5.3-flash"})
    assert [payload for ev, payload in events if ev == "delta"] == [{"text": "Hello "}, {"text": "world"}]
    assert events[-1] == ("done", {})


async def test_chat_message_midstream_failure_emits_error_event_and_prefirst_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_setup_db(monkeypatch)
    sid = uuid4()

    async def _failing_midstream():
        yield "partial "
        raise model_call_failed(CallSite.ADVISOR_CHAT, ModelFailureKind.UNAVAILABLE, "upstream boom")

    service_instance = MagicMock()
    service_instance.chat_stream = AsyncMock(
        return_value=ChatStream(
            session_id=sid,
            stream=_failing_midstream(),
            model_name="glm-5.3-flash",
            cached=False,
            metadata=SimpleNamespace(citations=[], actions=[]),
        )
    )
    monkeypatch.setattr(chat_router, "AIAdvisorService", lambda: service_instance)

    response = await chat_router.chat_message(ChatRequest(message="Hi"), user_id=uuid4())
    events = _parse_sse(await _collect_body(response))
    assert ("delta", {"text": "partial "}) in events
    assert ("error", {"error": "AI service temporarily unavailable."}) in events
    assert "[Stream interrupted" not in json.dumps(events)

    async def _empty_stream():
        if False:
            yield ""

    service_instance.chat_stream = AsyncMock(
        return_value=ChatStream(
            session_id=sid,
            stream=_empty_stream(),
            model_name="glm-5.3-flash",
            cached=False,
            metadata=ChatResponseMetadata(),
        )
    )
    empty_resp = await chat_router.chat_message(ChatRequest(message="Hi"), user_id=uuid4())
    assert empty_resp.status_code == 200
    empty_events = _parse_sse(await _collect_body(empty_resp))
    assert ("error", {"error": "AI service temporarily unavailable."}) in empty_events


async def test_chat_message_flushes_headers_and_heartbeat_before_slow_first_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE headers and initial `: ping` must flush immediately without blocking on thinking='high'."""
    _patch_setup_db(monkeypatch)
    monkeypatch.setattr(chat_router, "SSE_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    sid = uuid4()
    release_first_token = asyncio.Event()

    async def _slow_first_token():
        await release_first_token.wait()
        yield "Done"

    service_instance = MagicMock()
    service_instance.chat_stream = AsyncMock(
        return_value=ChatStream(
            session_id=sid,
            stream=_slow_first_token(),
            model_name="glm-5.3-high",
            cached=False,
            metadata=ChatResponseMetadata(),
        )
    )
    monkeypatch.setattr(chat_router, "AIAdvisorService", lambda: service_instance)

    response = await asyncio.wait_for(
        chat_router.chat_message(ChatRequest(message="Think carefully"), user_id=uuid4()),
        timeout=0.5,
    )
    assert response.status_code == 200
    assert response.headers["x-session-id"] == str(sid)

    iterator = response.body_iterator.__aiter__()
    first_frame = await asyncio.wait_for(anext(iterator), timeout=0.5)
    second_frame = await asyncio.wait_for(anext(iterator), timeout=0.5)
    keepalive_frame = await asyncio.wait_for(anext(iterator), timeout=0.5)
    assert first_frame == b": ping\n\n"
    assert b"event: meta" in second_frame
    assert keepalive_frame == b": ping\n\n"

    release_first_token.set()
    tail_chunks: list[bytes] = []
    async for chunk in iterator:
        tail_chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
    events = _parse_sse((second_frame + b"".join(tail_chunks)).decode("utf-8"))
    assert ("delta", {"text": "Done"}) in events
    assert events[-1] == ("done", {})


async def test_suggestions_degrades_to_static_suggestions_on_domain_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat suggestions gracefully degrade to static fallback while recording degraded telemetry."""
    from src.platform import DomainError

    degraded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        chat_router,
        "record_core_loop_degraded",
        lambda *, stage, reason: degraded.append((stage, reason)),
    )
    service_instance = MagicMock()
    service_instance.get_advisor_suggestions = AsyncMock(side_effect=DomainError("advisor broken"))
    monkeypatch.setattr(chat_router, "AIAdvisorService", lambda: service_instance)

    ctx = SimpleNamespace(db=AsyncMock(), user_id=uuid4(), get_base_currency=AsyncMock(return_value="SGD"))
    resp = await chat_router.suggestions(include_structured=True, ctx=ctx)
    assert resp.suggestions
    assert resp.structured_suggestions == []
    assert degraded == [("chat_suggestions", "DomainError")]
