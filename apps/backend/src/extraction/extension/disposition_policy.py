"""Runtime binding for the extraction-owned statement disposition policy."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.extraction.base.disposition import (
    DispositionMode,
    DispositionPolicy,
    StatementDispositionPolicySnapshot,
)
from src.extraction.extension.ai_settings import classification_enabled


async def statement_disposition_policy_for_user(db: AsyncSession, user_id: UUID) -> DispositionPolicy:
    """The policy that a report package records for this user."""
    return DispositionPolicy(live_llm_proposals_enabled=await classification_enabled(db, user_id))


def current_statement_disposition_policy_snapshot(
    *,
    mode: DispositionMode | None = None,
    policy: DispositionPolicy | None = None,
) -> StatementDispositionPolicySnapshot:
    """Capture the runtime facts that govern one disposition decision or package assembly."""
    effective_policy = policy or DispositionPolicy()
    effective_mode = mode if mode is not None else DispositionMode.ENFORCE
    live_llm = (
        effective_policy.live_llm_proposals_enabled
        if effective_policy.live_llm_proposals_enabled is not None
        else settings.enable_ai_classification
    )
    return StatementDispositionPolicySnapshot(
        schema_version="1",
        policy_version=effective_policy.version,
        mode=effective_mode,
        machine_confidence_threshold=effective_policy.authoritative_threshold,
        # P&L uses the same authoritative gate as all commands. Recording it
        # separately makes a future policy split observable rather than implicit.
        pnl_effect_confidence_threshold=effective_policy.authoritative_threshold,
        unknown_intent_outcome="review",
        ambiguous_intent_outcome="review",
        live_llm_proposals_enabled=live_llm,
        deployment_git_sha=settings.git_commit_sha,
    )
