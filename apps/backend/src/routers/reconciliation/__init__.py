"""Reconciliation API router package."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession

from src.observability import get_logger
from src.reconciliation import (
    ReconciliationMatch,
    execute_matching,
    load_entry_summaries_for_matches,
    load_transactions_for_matches,
)
from src.schemas.reconciliation import (
    BankTransactionSummary,
    JournalEntrySummary,
    ReconciliationMatchResponse,
    ReconciliationStatusEnum,
)

logger = get_logger(__name__)


def _build_match_response(
    match: ReconciliationMatch,
    *,
    transaction: Any | None = None,
    entry_summaries: Mapping[str, Any] | None = None,
) -> ReconciliationMatchResponse:
    summaries = entry_summaries or {}
    return ReconciliationMatchResponse(
        id=match.id,
        atomic_txn_id=match.atomic_txn_id,
        journal_entry_ids=match.journal_entry_ids,
        match_score=match.match_score,
        score_breakdown=match.score_breakdown,
        status=ReconciliationStatusEnum(match.status.value),
        version=match.version,
        superseded_by_id=match.superseded_by_id,
        created_at=match.created_at,
        updated_at=match.updated_at,
        transaction=BankTransactionSummary.model_validate(transaction) if transaction else None,
        entries=[
            JournalEntrySummary.model_validate(s, from_attributes=True)
            for eid in (match.journal_entry_ids or [])
            if (s := summaries.get(eid)) is not None
        ],
    )


async def _load_match_responses(
    db: AsyncSession, matches: Sequence[ReconciliationMatch], user_id: UUID
) -> list[ReconciliationMatchResponse]:
    if not matches:
        return []
    entry_summaries = await load_entry_summaries_for_matches(db, matches, user_id)
    txn_map = await load_transactions_for_matches(db, matches, user_id)
    return [
        _build_match_response(m, transaction=txn_map.get(m.atomic_txn_id), entry_summaries=entry_summaries)
        for m in matches
    ]


from src.routers.reconciliation import checks, matching, unmatched  # noqa: E402
from src.routers.reconciliation.checks import (  # noqa: E402
    get_stage2_review_queue,
    list_consistency_checks,
    resolve_consistency_check,
    run_stage2_checks,
)
from src.routers.reconciliation.matching import (  # noqa: E402
    batch_update_matches,
    list_matches,
    pending_review_queue,
    reconciliation_stats,
    run_reconciliation,
    update_match_decision,
)
from src.routers.reconciliation.unmatched import (  # noqa: E402
    get_processing_summary,
    list_anomalies,
    list_processing_pending,
    list_unmatched,
    post_reconciliation_adjustment,
    submit_unmatched_reviewed_disposition,
)

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])
router.include_router(matching.router)
router.include_router(unmatched.router)
router.include_router(checks.router)

__all__ = [
    "_build_match_response",
    "_load_match_responses",
    "batch_update_matches",
    "checks",
    "execute_matching",
    "get_processing_summary",
    "get_stage2_review_queue",
    "list_anomalies",
    "list_consistency_checks",
    "list_matches",
    "list_processing_pending",
    "list_unmatched",
    "logger",
    "matching",
    "pending_review_queue",
    "post_reconciliation_adjustment",
    "reconciliation_stats",
    "resolve_consistency_check",
    "router",
    "run_reconciliation",
    "run_stage2_checks",
    "submit_unmatched_reviewed_disposition",
    "unmatched",
    "update_match_decision",
]
