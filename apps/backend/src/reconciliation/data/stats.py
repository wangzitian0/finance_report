"""Reconciliation statistics aggregation (split from reconciliation.py)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import any_, bindparam, distinct, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PGUUID
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import RECONCILIATION_AUTO_ACCEPT_SCORE, RECONCILIATION_REVIEW_SCORE
from src.audit.ratio import Ratio
from src.book import read_book_rows
from src.config import settings
from src.extraction import list_effective_atomic_transaction_ids
from src.observability import get_logger
from src.reconciliation.base.classification_vocabulary import ClassificationStatus
from src.reconciliation.extension.repository import posted_statement_source_ids
from src.reconciliation.orm.classification import TransactionClassification
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

__all__ = [
    "RECONCILIATION_AUTO_ACCEPT_SCORE",
    "RECONCILIATION_REVIEW_SCORE",
    "ReconciliationStats",
    "get_reconciliation_stats",
    "posted_statement_source_ids",
]


@dataclass(frozen=True)
class ReconciliationStats:
    """Reconciliation statistics dataclass."""

    total_transactions: int
    matched_transactions: int
    unmatched_transactions: int
    pending_review: int
    auto_accepted: int
    match_rate: float
    score_distribution: dict[str, int] | None = None
    unclassified_or_low_confidence_count: int = 0


async def _stats_of_the_book(db: AsyncSession, user_id: UUID) -> ReconciliationStats:
    """The movements in the books. One without a real category waits for a person."""
    waits = {of.event_id: of.to_confirm for of in await read_book_rows(db, user_id) if of.event_id is not None}
    unknown = sum(waits.values())
    known = len(waits) - unknown
    return ReconciliationStats(
        total_transactions=len(waits),
        matched_transactions=known,
        unmatched_transactions=unknown,
        pending_review=0,
        auto_accepted=known,
        match_rate=float(Ratio.fraction_or_zero(known, len(waits)).to_percent()),
        score_distribution={},
    )


async def get_reconciliation_stats(
    db: AsyncSession,
    user_id: UUID,
    *,
    include_distribution: bool = False,
) -> ReconciliationStats:
    """Get reconciliation statistics for a user.

    Counts Layer-2 atomic transactions and their reconciliation matches.
    A transaction is "matched" when it has an active (non-superseded)
    accepted/auto-accepted match; "unmatched" otherwise.
    """
    if settings.book_from_rows:
        return await _stats_of_the_book(db, user_id)
    # The effective transactions of the user. The membership filter is costly, so it runs once.
    # Each later statement names these ids. A statement on ``reconciliation_matches`` then reads
    # the matches of these transactions through the ``atomic_txn_id`` index. A match has no
    # ``user_id``: a join without the ids lets the planner scan the matches of all users (#2617).
    # Stage-2 stats cover only APPROVED statements plus standalone/manual rows (#2826).
    effective_ids = await list_effective_atomic_transaction_ids(db, user_id, include_pending_stage1=False)
    total = len(effective_ids)
    effective_ids_array = bindparam("effective_ids", effective_ids, type_=ARRAY(PGUUID(as_uuid=True)), unique=True)
    match_is_effective = ReconciliationMatch.atomic_txn_id == any_(effective_ids_array)

    # Match status counts over the matches of the effective transactions
    match_base = (
        select(func.count(ReconciliationMatch.id))
        .where(match_is_effective)
        .where(ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED)
        .where(ReconciliationMatch.superseded_by_id.is_(None))
    )

    # Count DISTINCT atomic transactions that are reconciled: they carry an
    # accepted/auto-accepted match, or the system posted them from their own
    # statement (#2465). Counting distinct ids keeps match_rate at most 100%.
    accepted_match_ids = (
        select(ReconciliationMatch.atomic_txn_id)
        .where(match_is_effective)
        .where(ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED)
        .where(ReconciliationMatch.superseded_by_id.is_(None))
        .where(
            ReconciliationMatch.status.in_(
                [
                    ReconciliationStatus.ACCEPTED,
                    ReconciliationStatus.AUTO_ACCEPTED,
                ]
            )
        )
    )
    posted_source_ids = posted_statement_source_ids(user_id)
    accepted_rows = set((await db.execute(accepted_match_ids)).scalars().all())
    posted_rows = set((await db.execute(posted_source_ids)).scalars().all())
    matched = len((accepted_rows | posted_rows) & set(effective_ids))
    pending_result = await db.execute(
        select(func.count(distinct(ReconciliationMatch.atomic_txn_id)))
        .where(match_is_effective)
        .where(ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW)
        .where(ReconciliationMatch.superseded_by_id.is_(None))
        .where(ReconciliationMatch.atomic_txn_id.notin_(accepted_match_ids))
        .where(ReconciliationMatch.atomic_txn_id.notin_(posted_source_ids))
    )
    auto_result = await db.execute(match_base.where(ReconciliationMatch.status == ReconciliationStatus.AUTO_ACCEPTED))

    pending = pending_result.scalar_one()
    auto = auto_result.scalar_one()
    unmatched = max(total - matched - pending, 0)

    # Score distribution (optional)
    score_distribution: dict[str, int] | None = None
    if include_distribution:
        score_result = await db.execute(
            select(ReconciliationMatch.match_score)
            .where(match_is_effective)
            .where(ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)))
            .where(ReconciliationMatch.superseded_by_id.is_(None))
        )
        scores = score_result.scalars().all()
        buckets = {"0-59": 0, "60-79": 0, "80-89": 0, "90-100": 0}
        for score in scores:
            if score < 60:
                buckets["0-59"] += 1
            elif score < 80:
                buckets["60-79"] += 1
            elif score < 90:
                buckets["80-89"] += 1
            else:
                buckets["90-100"] += 1
        score_distribution = buckets

    # Compute match rate with zero-division guard. The API still exposes a JSON
    # number, but the percent boundary is the shared Ratio policy.
    match_rate_ratio = Ratio.fraction_or_zero(matched, total)
    match_rate = float(match_rate_ratio.to_percent())

    unclassified_count = 0
    if effective_ids:
        unclassified_result = await db.execute(
            select(func.count(distinct(TransactionClassification.atomic_txn_id)))
            .where(TransactionClassification.atomic_txn_id == any_(effective_ids_array))
            .where(TransactionClassification.status.in_((ClassificationStatus.DRAFT, ClassificationStatus.APPLIED)))
            .where(
                or_(
                    TransactionClassification.tags["category"].astext == "UNCLASSIFIED",
                    TransactionClassification.confidence_score < 60,
                )
            )
        )
        unclassified_count = int(unclassified_result.scalar_one() or 0)

    return ReconciliationStats(
        total_transactions=total,
        matched_transactions=matched,
        unmatched_transactions=unmatched,
        pending_review=pending,
        auto_accepted=auto,
        match_rate=match_rate,
        score_distribution=score_distribution,
        unclassified_or_low_confidence_count=unclassified_count,
    )
