"""Advisor base value objects, status enums, and chat response metadata."""

from __future__ import annotations

import enum
from typing import Annotated

from pydantic import BaseModel, Field

from src.platform import default_list

HrefStr = Annotated[str, Field(min_length=1, max_length=500)]
TierStr = Annotated[str, Field(min_length=1, max_length=40)]


class ChatSessionStatus(str, enum.Enum):
    """Lifecycle status for chat sessions."""

    ACTIVE = "active"
    DELETED = "deleted"

    @classmethod
    def _missing_(cls, value: object) -> ChatSessionStatus | None:
        if isinstance(value, str):
            val_lower = value.lower()
            for member in cls:
                if member.value == val_lower:
                    return member
        return None


class ChatMessageRole(str, enum.Enum):
    """Chat message role mapping to LLM roles."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"

    @classmethod
    def _missing_(cls, value: object) -> ChatMessageRole | None:
        if isinstance(value, str):
            val_lower = value.lower()
            for member in cls:
                if member.value == val_lower:
                    return member
        return None


class AdvisorSuggestion(BaseModel):
    """Structured recommendation returned by the AI advisor."""

    basis: Annotated[str, Field(min_length=1, max_length=240)]
    confidence_tier: TierStr
    source_refs: list[str] = default_list()
    limitation: HrefStr
    next_action_href: HrefStr


class ChatCitation(BaseModel):
    """Grounding citation attached to an advisor reply."""

    label: Annotated[str, Field(min_length=1, max_length=120)]
    source_ref: Annotated[str, Field(min_length=1, max_length=160)]
    confidence_tier: TierStr
    href: HrefStr


class ChatActionChip(BaseModel):
    """Action link chip surfaced in an advisor reply."""

    kind: Annotated[str, Field(min_length=1, max_length=80)]
    label: Annotated[str, Field(min_length=1, max_length=80)]
    href: HrefStr
    count: Annotated[int, Field(ge=0)] | None = None


class ChatResponseMetadata(BaseModel):
    """Grounding metadata envelope attached to an advisor stream or message."""

    citations: list[ChatCitation] = default_list()
    actions: list[ChatActionChip] = default_list()
