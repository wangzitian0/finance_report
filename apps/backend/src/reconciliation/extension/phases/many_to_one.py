"""Many-to-one phase for reconciliation matching."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import AtomicTransactionView
from src.ledger import JournalEntryStatus, JournalEntryView, mark_journal_entries_reconciled_by_ids
from src.reconciliation.base import ReconciliationRepository
from src.reconciliation.extension.candidate_policy import build_many_to_one_groups, prune_candidates
from src.reconciliation.extension.entry_reads import _candidate_is_better, is_entry_balanced, settling_entries
from src.reconciliation.extension.matching import (
    MatchingContext,
    _mark_auto_accepted_entry_reconciled,
    auto_accept,
    score_group,
)
from src.reconciliation.orm.reconciliation import DispositionKind, ReconciliationMatch, ReconciliationStatus


async def run_many_to_one_phase(
    db: AsyncSession,
    *,
    transactions: list[AtomicTransactionView],
    matched_txn_ids: set[UUID],
    context: MatchingContext,
    repository: ReconciliationRepository,
    user_id: UUID,
) -> list[ReconciliationMatch]:
    """Run many-to-one grouping and candidate scoring."""
    created_matches: list[ReconciliationMatch] = []
    groups = build_many_to_one_groups(transactions, context.account_ids)
    for group in groups:
        if all(txn.id in matched_txn_ids for txn in group):
            continue
        group_total = sum((txn.amount for txn in group), Decimal("0.00"))
        group_date = max(txn.txn_date for txn in group)
        account_id = context.account_ids.get(group[0].id)
        candidates = [
            entry
            for entry in context.get_candidates_for_date(group_date)
            if context.claims.is_free(entry, account_id, group[0].id)
        ]
        candidates = settling_entries(candidates, group[0].direction, currency=group[0].currency, account_id=account_id)
        if not candidates:
            continue
        candidates = prune_candidates(
            candidates,
            txn_date=group_date,
            target_amount=group_total,
            currency=group[0].currency,
            direction=group[0].direction,
            account_id=account_id,
        )

        best_candidate = None
        best_entry = None
        history_score = await context.get_cached_pattern_score(group[0])

        for entry in candidates:
            if not is_entry_balanced(entry, base_currency=context.base_currency):
                continue

            candidate = await score_group(
                db,
                group[0],
                [entry],
                context.config,
                user_id=user_id,
                group_amount=group_total,
                history_score=history_score,
                semantic_scores=context.semantic_scores,
                account_id=account_id,
            )
            candidate.breakdown["group_total"] = str(group_total)
            if candidate.score >= context.config.pending_review and _candidate_is_better(
                candidate, best_candidate, context.entries_by_id
            ):
                best_candidate = candidate
                best_entry = entry

        if best_candidate and best_entry:
            context.claims.hold(best_candidate.journal_entry_ids or [], account_id)
            status = (
                ReconciliationStatus.AUTO_ACCEPTED
                if auto_accept(best_candidate.score, context.config)
                else ReconciliationStatus.PENDING_REVIEW
            )
            for txn in group:
                if txn.id in matched_txn_ids:
                    continue
                existing_match = await repository.claim_transaction(txn.id)
                if existing_match:
                    existing_je_ids = set(existing_match.journal_entry_ids or [])
                    new_je_ids = set(best_candidate.journal_entry_ids or [])
                    if existing_je_ids == new_je_ids:
                        matched_txn_ids.add(txn.id)
                        continue
                    existing_match.status = ReconciliationStatus.SUPERSEDED

                match_kwargs = {
                    "journal_entry_ids": best_candidate.journal_entry_ids,
                    "match_score": best_candidate.score,
                    "score_breakdown": best_candidate.breakdown,
                    "status": status,
                }
                match_kwargs["atomic_txn_id"] = txn.id

                match = ReconciliationMatch(**match_kwargs)
                match.disposition_kind = DispositionKind.JOURNAL_MATCH
                await repository.add_match(match)

                if existing_match:
                    await db.flush()
                    existing_match.superseded_by_id = match.id

                created_matches.append(match)
                matched_txn_ids.add(txn.id)
                if status == ReconciliationStatus.AUTO_ACCEPTED and best_entry.status != JournalEntryStatus.VOID:
                    if isinstance(best_entry, JournalEntryView):
                        await mark_journal_entries_reconciled_by_ids(
                            db,
                            user_id=user_id,
                            entry_ids=[best_entry.id],
                            promote_source_type=JournalEntrySourceType.AUTO_MATCHED,
                        )
                    else:
                        _mark_auto_accepted_entry_reconciled(best_entry)
    return created_matches
