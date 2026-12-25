"""Pydantic transport schemas for AI chat endpoints."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.advisor import (
    AdvisorSuggestion,
    ChatActionChip,
    ChatCitation,
    ChatMessageRole,
    ChatResponseMetadata,
    ChatSessionStatus,
)
from src.schemas.base import default_list


class ChatRequest(BaseModel):
    message: Annotated[str, Field(min_length=1, max_length=4000)]
    session_id: UUID | None = None


class ChatMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    role: ChatMessageRole
    content: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    model_name: str | None = None
    created_at: datetime


class ChatMessagePreview(BaseModel):
    role: ChatMessageRole
    content: str
    created_at: datetime


class ChatSessionResponse(BaseModel):
    id: UUID
    title: str | None
    status: ChatSessionStatus
    created_at: datetime
    updated_at: datetime
    last_active_at: datetime | None
    message_count: int = 0
    last_message: ChatMessagePreview | None = None
    messages: list[ChatMessageResponse] = default_list()


class ChatHistoryResponse(BaseModel):
    sessions: list[ChatSessionResponse]


class ChatSuggestionsResponse(BaseModel):
    suggestions: list[str]
    structured_suggestions: list[AdvisorSuggestion] = default_list()
    degraded: bool = False
    degraded_reason: str | None = None


__all__ = [
    "AdvisorSuggestion",
    "ChatActionChip",
    "ChatCitation",
    "ChatHistoryResponse",
    "ChatMessagePreview",
    "ChatMessageResponse",
    "ChatRequest",
    "ChatResponseMetadata",
    "ChatSessionResponse",
    "ChatSuggestionsResponse",
]
