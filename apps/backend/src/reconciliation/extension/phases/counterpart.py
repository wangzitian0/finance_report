"""Cover the rows whose money another account's row already posted."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import AtomicTransactionView
from src.reconciliation.base import ReconciliationRepository
from src.reconciliation.extension.counterpart import closeness, cover_row
from src.reconciliation.extension.entry_reads import entry_bank_side_amount
from src.reconciliation.extension.matching import MatchingContext
from src.reconciliation.orm.reconciliation import ReconciliationMatch


async def run_counterpart_phase(
    db: AsyncSession,
    *,
    transactions: list[AtomicTransactionView],
    matched_txn_ids: set[UUID],
    context: MatchingContext,
    repository: ReconciliationRepository,
    user_id: UUID,
) -> list[ReconciliationMatch]:
    """Match a row to the entry that the other account's row posted, when that entry names the row's account.

    No score decides here and no person is asked: the entry says that this account moved, this way, by this amount.
    Each side takes one row, so two payments of the same amount stay two.
    """
    pairs = []
    for txn in transactions:
        account_id = context.account_ids.get(txn.id)
        if txn.id in matched_txn_ids or account_id is None:
            continue
        for entry in context.get_candidates_for_date(txn.txn_date):
            source = context.claims.posted_from.get(str(entry.id))
            if source is None or source[1] == account_id:
                continue
            moved = entry_bank_side_amount(entry, txn.direction, currency=txn.currency, account_id=account_id)
            if moved == txn.amount:
                order = closeness(txn.txn_date, entry.entry_date, txn.description, entry.memo)
                pairs.append((order, str(txn.id), str(entry.id), txn, account_id, entry))

    created_matches: list[ReconciliationMatch] = []
    for *_order, txn, account_id, entry in sorted(pairs, key=lambda pair: pair[:3]):
        if txn.id in matched_txn_ids or not context.claims.is_free(entry, account_id, txn.id):
            continue
        if await repository.claim_transaction(txn.id):
            continue
        created_matches.append(
            await cover_row(db, repository=repository, user_id=user_id, txn_id=txn.id, entry=entry, breakdown={})
        )
        context.claims.hold([str(entry.id)], account_id)
        matched_txn_ids.add(txn.id)
    return created_matches
