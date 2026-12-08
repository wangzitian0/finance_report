"""``advisor`` — the backend implementation of the ``advisor`` package (#1425/#1671).

The application-layer AI financial advisor (EPIC-006 / EPIC-021): a read-only
conversational interface over the user's financial state.  The advisor
**never writes a ledger number**: the model has no tool, its rules (secrets,
read-only, finance scope, data limits) stand in the system prompt in priority
order (#3209), and long number runs and card numbers are redacted in the user
message and in the streamed reply.

Physically moved here from ``src/services/ai_advisor/`` (#1671 Wave B),
absorbing ``prompts/ai_advisor.py`` and ``models/chat.py`` (→ ``orm/chat.py``).
The reporting-owned annualized-income schedule moved with the report package.
Cross-domain reads go through each
package's published root (``platform``/``portfolio``/``pricing``/
``reconciliation``/``llm``/``audit``/``reporting``); the one read whose owner
still lives in the app remainder (the observed-FX-pair composer, pending
#1610) is injected through the ``extension/app_reads.py`` port, wired by the
composition root (``src/main.py``).

This ``__all__`` is the package's published language (spec in ``common/advisor/readme.md``).
"""

from src.advisor.base.guardrails import (
    StreamRedactor,
    detect_language,
    ensure_disclaimer,
    normalize_question,
    redact_sensitive,
)
from src.advisor.base.prompt import DISCLAIMER_EN, DISCLAIMER_ZH, get_ai_advisor_prompt
from src.advisor.base.types import (
    AdvisorSuggestion,
    ChatActionChip,
    ChatCitation,
    ChatMessageRole,
    ChatResponseMetadata,
    ChatSessionStatus,
)
from src.advisor.extension.app_reads import register_fx_pairs_read
from src.advisor.extension.cache import ResponseCache
from src.advisor.extension.service import AIAdvisorError, AIAdvisorService, ChatStream
from src.advisor.extension.sessions import (
    get_active_chat_session_with_messages,
    list_chat_sessions_with_previews,
    soft_delete_chat_session,
)
from src.advisor.extension.tools import AdvisorToolDeps, build_advisor_tools

__all__ = [
    "AIAdvisorError",
    "AIAdvisorService",
    "AdvisorSuggestion",
    "AdvisorToolDeps",
    "ChatActionChip",
    "ChatCitation",
    "ChatMessageRole",
    "ChatResponseMetadata",
    "ChatSessionStatus",
    "ChatStream",
    "DISCLAIMER_EN",
    "DISCLAIMER_ZH",
    "ResponseCache",
    "StreamRedactor",
    "build_advisor_tools",
    "detect_language",
    "ensure_disclaimer",
    "get_active_chat_session_with_messages",
    "get_ai_advisor_prompt",
    "list_chat_sessions_with_previews",
    "normalize_question",
    "redact_sensitive",
    "register_fx_pairs_read",
    "register_orm",
    "soft_delete_chat_session",
]


def register_orm() -> None:
    """Register advisor ORM mappers on Base.metadata."""
    from src.advisor.orm import chat as _chat  # noqa: F401
