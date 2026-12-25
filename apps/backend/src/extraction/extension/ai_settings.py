"""The AI settings of a user: the user override on top of the process default.

Pure policy evaluation lives in ``src.extraction.base.ai_settings``. This extension
module binds the process defaults from ``src.config.settings`` and resolves user
overrides via ``src.identity.get_user_ai_overrides``.
"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.extraction.base.ai_settings import evaluate_classification_enabled, evaluate_look_budget
from src.identity import get_user_ai_overrides


def effective_classification(overrides: Mapping[str, object] | None) -> bool:
    """The flag, with the per-user ``ai_settings`` override on top."""
    return evaluate_classification_enabled(overrides, default=settings.enable_ai_classification)


async def _resolve_overrides(
    db: AsyncSession, user_id: UUID, overrides: Mapping[str, object] | None
) -> Mapping[str, object]:
    if overrides is not None:
        return overrides
    return await get_user_ai_overrides(db, user_id)


async def classification_enabled(
    db: AsyncSession,
    user_id: UUID,
    *,
    overrides: Mapping[str, object] | None = None,
) -> bool:
    resolved = await _resolve_overrides(db, user_id, overrides)
    return effective_classification(resolved)


async def look_budget(db: AsyncSession, user_id: UUID) -> int:
    """The tokens that the pictures of one upload may cost this user. 0 when the AI is off for them."""
    overrides = await get_user_ai_overrides(db, user_id)
    return evaluate_look_budget(overrides) if effective_classification(overrides) else 0
