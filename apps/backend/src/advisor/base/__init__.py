"""``advisor.base`` — the pure core: prompt language, constants, types, guardrails.

Downward-only (mechanism A): nothing here imports the package's own
``extension/`` or ``data/`` layers, other domains, or I/O infrastructure.
"""

from src.advisor.base.types import (
    AdvisorSuggestion,
    ChatCitation,
    ChatMessageRole,
    ChatResponseMetadata,
    ChatSessionStatus,
)

__all__ = [
    "AdvisorSuggestion",
    "ChatCitation",
    "ChatMessageRole",
    "ChatResponseMetadata",
    "ChatSessionStatus",
]
