"""Shared Server-Sent Events parser for `/api/chat` E2E and benchmark clients."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ParsedChatStream:
    """Structured result extracted from an `/api/chat` SSE or plain response."""

    text: str
    session_id: str | None = None
    model_name: str | None = None
    advisor_metadata: dict[str, Any] | None = None


def _lookup_header(headers: Mapping[str, str] | None, target: str) -> str | None:
    if not headers:
        return None
    target_lower = target.lower()
    for key, value in headers.items():
        if str(key).lower() == target_lower:
            stripped = str(value).strip()
            return stripped or None
    return None


def _parse_json_dict(raw: str) -> dict[str, Any] | None:
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    return dict(loaded) if isinstance(loaded, Mapping) else None


def parse_chat_sse_stream(
    raw_body: str,
    headers: Mapping[str, str] | None = None,
) -> ParsedChatStream:
    """Decode an `/api/chat` SSE frame stream (or plain text mock) into structured fields."""
    normalized = (raw_body or "").replace("\r\n", "\n")
    has_sse_marker = any(
        line.startswith(("event:", "data:")) for line in normalized.split("\n")
    )

    chunks: list[str] = []
    meta_session_id: str | None = None
    meta_model_name: str | None = None
    meta_advisor: dict[str, Any] | None = None

    if has_sse_marker:
        for frame in normalized.split("\n\n"):
            if not frame.strip():
                continue
            event_type = "message"
            data_lines: list[str] = []
            for line in frame.split("\n"):
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                continue
            raw_data = "\n".join(data_lines)
            if event_type == "error":
                parsed_err = _parse_json_dict(raw_data)
                detail = (
                    parsed_err.get("error")
                    if parsed_err and parsed_err.get("error") is not None
                    else raw_data
                )
                raise RuntimeError(f"Chat SSE stream error: {detail}")
            if event_type == "meta":
                parsed_meta = _parse_json_dict(raw_data)
                if parsed_meta:
                    if parsed_meta.get("session_id") is not None:
                        meta_session_id = str(parsed_meta["session_id"])
                    if parsed_meta.get("model_name") is not None:
                        meta_model_name = str(parsed_meta["model_name"])
                    if isinstance(parsed_meta.get("advisor_metadata"), Mapping):
                        meta_advisor = dict(parsed_meta["advisor_metadata"])
            elif event_type == "delta":
                parsed_delta = _parse_json_dict(raw_data)
                if parsed_delta is not None:
                    piece = parsed_delta.get("text")
                    if piece is not None:
                        chunks.append(str(piece))
                else:
                    chunks.append(raw_data)
        text = "".join(chunks)
    else:
        text = raw_body

    header_meta_raw = _lookup_header(headers, "x-advisor-metadata")
    header_advisor = _parse_json_dict(header_meta_raw) if header_meta_raw else None
    resolved_advisor = header_advisor if header_advisor is not None else meta_advisor
    resolved_model = _lookup_header(headers, "x-model-name") or meta_model_name
    resolved_session = _lookup_header(headers, "x-session-id") or meta_session_id
    return ParsedChatStream(
        text=text,
        session_id=resolved_session,
        model_name=resolved_model,
        advisor_metadata=resolved_advisor,
    )
