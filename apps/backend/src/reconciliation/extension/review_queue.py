"""Reconciliation-match review queue: accept/reject/batch decisions + Stage 2 listing."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.extraction import (
    AtomicTransactionView,
    filter_owned_atomic_transaction_ids,
    get_atomic_transactions_by_ids,
    list_user_atomic_transaction_ids,
)
from src.ledger import (
    JournalEntryLike,
    JournalEntryStatus,
    get_journal_entry_by_id,
    is_taken_back_as_a_repeat,
    list_active_statement_journal_entry_ids,
    list_anchored_entries_by_ids,
    list_anchored_non_void_entries_for_transactions,
    list_non_void_processing_entry_ids,
    mark_journal_entries_reconciled_by_ids,
)
from src.observability import get_logger
from src.reconciliation.base.errors import (
    AmountMismatchError,
    EntryCreationError,
    EntryTakenBackError,
    MatchNotFoundError,
    UnresolvedConsistencyChecksError,
)
from src.reconciliation.base.repository import RELEASED_BY_VOID
from src.reconciliation.extension.consistency_checks import has_unresolved_checks
from src.reconciliation.extension.entry_reads import entry_bank_side_amount
from src.reconciliation.extension.repository import statement_account_ids
from src.reconciliation.extension.matching import (
    sync_reconciliation_matches_journal_entry_links_batch,
)
from src.reconciliation.orm.reconciliation import (
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationStatus,
)

logger = get_logger(__name__)


async def get_pending_items(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[ReconciliationMatch]:
    """Return pending review reconciliation matches."""
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return []
    result = await db.execute(
        select(ReconciliationMatch)
        .where(ReconciliationMatch.atomic_txn_id.in_(user_txn_ids))
        .where(ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW)
        .order_by(ReconciliationMatch.match_score.desc())
        .limit(limit)
        .offset(offset)
    )
    return cast(list[ReconciliationMatch], result.scalars().all())


async def count_pending_review_items(db: AsyncSession, *, user_id: UUID) -> int:
    """Return the exact user-scoped count for workflow-level review prompts."""
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return 0
    return int(
        await db.scalar(
            select(func.count(ReconciliationMatch.id))
            .where(ReconciliationMatch.atomic_txn_id.in_(user_txn_ids))
            .where(ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW)
        )
        or 0
    )


async def _get_locked_pending_match(db: AsyncSession, match_id: UUID | str, user_id: UUID) -> ReconciliationMatch:
    """Fetch and lock a user-owned reconciliation match or raise MatchNotFoundError."""
    match_txn_id = (
        await db.execute(select(ReconciliationMatch.atomic_txn_id).where(ReconciliationMatch.id == match_id))
    ).scalar_one_or_none()
    if match_txn_id is None or match_txn_id not in await filter_owned_atomic_transaction_ids(
        db, user_id, [match_txn_id]
    ):
        raise MatchNotFoundError("Match not found")
    match = (
        await db.execute(
            select(ReconciliationMatch)
            .where(ReconciliationMatch.id == match_id, ReconciliationMatch.atomic_txn_id == match_txn_id)
            .with_for_update(of=ReconciliationMatch)
        )
    ).scalar_one_or_none()
    if not match:
        raise MatchNotFoundError("Match not found")
    return match


def _amount_for_row(entry: JournalEntryLike, txn: AtomicTransactionView, account_id: UUID | None) -> Decimal:
    """What the entry moves for the row: its part on the row's account.

    The account is checked when candidates are chosen. An entry that does not move the account was suggested before
    the statement had one; a person who accepts it has decided that question, so the amount alone is compared.
    """
    if account_id is not None:
        own = entry_bank_side_amount(entry, txn.direction, currency=txn.currency, account_id=account_id)
        if own > 0:
            return own
    return entry_bank_side_amount(entry, txn.direction, currency=txn.currency)


async def accept_pending_matches(db: AsyncSession, matches: Sequence[ReconciliationMatch], *, user_id: UUID) -> int:
    """Accept already-locked pending matches after entry-balance verification.

    Loads the transactions and every referenced journal entry once, checks each amount, flips the
    entries to RECONCILED, and syncs the anchor links once. Returns the count of reconciled entries
    that the accepted matches reference.
    """
    pending = [m for m in matches if m.status == ReconciliationStatus.PENDING_REVIEW]
    if not pending:
        return 0
    txns = await get_atomic_transactions_by_ids(db, {m.atomic_txn_id for m in pending})
    accounts = await statement_account_ids(db, list(txns.values()), user_id=user_id)
    missing_txn_ids = [
        match.atomic_txn_id for match in pending if not match.journal_entry_ids and match.atomic_txn_id in txns
    ]
    preloaded_entries: dict[UUID, JournalEntryLike] = {}
    if missing_txn_ids:
        matched_entries = await list_anchored_non_void_entries_for_transactions(
            db,
            user_id=user_id,
            transaction_ids=missing_txn_ids,
            for_update=True,
            include_lines_with_account=True,
        )
        entries_by_txn: dict[UUID, JournalEntryLike] = {}
        for entry in matched_entries:
            if entry.source_id is not None and entry.source_id not in entries_by_txn:
                entries_by_txn[entry.source_id] = entry
        for match in pending:
            if match.journal_entry_ids or match.atomic_txn_id not in txns:
                continue
            existing_entry = entries_by_txn.get(match.atomic_txn_id)
            if existing_entry is None:
                raise EntryCreationError(
                    "Authoritative economic disposition is required before accepting a reconciliation match; "
                    "a pre-existing journal entry must exist, so post the source transaction first"
                )
            match.journal_entry_ids = [str(existing_entry.id)]
            preloaded_entries[existing_entry.id] = existing_entry

    entry_ids_by_match = {m: {UUID(e) for e in m.journal_entry_ids or []} for m in pending}
    all_ids = set().union(*entry_ids_by_match.values())
    remaining_ids = all_ids - preloaded_entries.keys()
    entries = {eid: preloaded_entries[eid] for eid in all_ids if eid in preloaded_entries}
    if remaining_ids:
        entries.update(
            {
                e.id: e
                for e in await list_anchored_entries_by_ids(
                    db,
                    user_id=user_id,
                    entry_ids=remaining_ids,
                    include_lines_with_account=True,
                )
            }
        )
    for match in pending:
        ids = entry_ids_by_match[match]
        txn = txns.get(match.atomic_txn_id)
        if ids and txn:
            if not ids <= entries.keys():
                raise EntryCreationError(
                    "Reconciliation match references a journal entry without current decision authority"
                )
            total_entry_amount = sum(_amount_for_row(entries[i], txn, accounts.get(match.atomic_txn_id)) for i in ids)
            tolerance = max(txn.amount * Decimal("0.01"), Decimal("0.10"))
            if abs(total_entry_amount - txn.amount) > tolerance:
                raise AmountMismatchError(
                    f"Amount mismatch: transaction={txn.amount}, entries={total_entry_amount}, tolerance={tolerance}"
                )
        match.status = ReconciliationStatus.ACCEPTED
        match.version += 1
    all_accepted_ids = {i for ids in entry_ids_by_match.values() for i in ids if i in entries}
    reconciled_ids = await mark_journal_entries_reconciled_by_ids(
        db,
        user_id=user_id,
        entry_ids=all_accepted_ids,
    )
    await db.flush()
    await sync_reconciliation_matches_journal_entry_links_batch(db, pending, user_id=user_id, known_candidates=entries)
    return sum(i in reconciled_ids for ids in entry_ids_by_match.values() for i in ids if i in entries)


async def accept_match(
    db: AsyncSession,
    match_id: UUID,
    *,
    user_id: UUID,
) -> ReconciliationMatch:
    """Accept one pending reconciliation match after entry-balance verification."""
    match = await _get_locked_pending_match(db, match_id, user_id)
    await accept_pending_matches(db, [match], user_id=user_id)
    return match


async def reject_match(
    db: AsyncSession,
    match_id: UUID | str,
    *,
    user_id: UUID,
) -> ReconciliationMatch:
    """Reject a pending reconciliation match."""
    match = await _get_locked_pending_match(db, match_id, user_id)
    if match.status != ReconciliationStatus.PENDING_REVIEW:
        return match

    match.status = ReconciliationStatus.REJECTED
    match.version += 1
    await db.flush()
    return match


async def supersede_transaction_transfer_legs(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    reason: str,
) -> None:
    """Find and supersede any active ReconciliationMatch and void any Processing transfer leg for transaction_id."""
    from src.ledger import find_processing_account, void_journal_entry, void_linked_fx_settlement_entries

    matches_result = await db.execute(
        select(ReconciliationMatch)
        .where(ReconciliationMatch.atomic_txn_id == transaction_id)
        .where(ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)))
        .with_for_update()
    )
    active_matches = list(matches_result.scalars().all())

    entry_ids_to_void: set[UUID] = set()
    for match in active_matches:
        match.status = ReconciliationStatus.SUPERSEDED
        match.version += 1
        if match.journal_entry_ids:
            for jid in match.journal_entry_ids:
                try:
                    entry_ids_to_void.add(UUID(jid))
                except (ValueError, TypeError):
                    pass

    processing_account = await find_processing_account(db, user_id)
    if processing_account is not None:
        for eid in await list_non_void_processing_entry_ids(
            db,
            user_id=user_id,
            source_id=transaction_id,
            processing_account_id=processing_account.id,
        ):
            entry_ids_to_void.add(eid)

    voided_ids: list[UUID] = []
    for eid in entry_ids_to_void:
        entry = await get_journal_entry_by_id(db, eid)
        if entry is not None and entry.status != JournalEntryStatus.VOID:
            await void_journal_entry(
                db,
                eid,
                reason=reason,
                user_id=user_id,
                allow_reconciled=True,
            )
            voided_ids.append(eid)

    if voided_ids:
        await void_linked_fx_settlement_entries(
            db,
            user_id=user_id,
            voided_entry_ids=voided_ids,
            reason=reason,
        )

    await db.flush()


async def release_transaction_dispositions(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_ids: Sequence[UUID],
    reason: str,
) -> int:
    """Supersede the active matches of rows that a rejected or retired statement released (#2888).

    The caller names only rows that no other statement keeps. The call reads the rows of ``user_id`` alone.
    It voids no entry: the statement owner voids the entries after this call. A match of any other row to one of
    those entries goes too: that row stands on its own again, and its approval posts it. A superseded match leaves
    every reader of current dispositions, so a transfer pair that held it is no longer a current pair.
    Return the number of matches that changed.
    """
    if not transaction_ids:
        return 0
    owned_ids = await filter_owned_atomic_transaction_ids(db, user_id, transaction_ids)
    if not owned_ids:
        return 0
    entries_to_void = await list_active_statement_journal_entry_ids(
        db,
        user_id=user_id,
        source_ids=list(owned_ids),
        source_types=(*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM),
    )
    result = await db.execute(
        select(ReconciliationMatch)
        .where(
            or_(
                ReconciliationMatch.atomic_txn_id.in_(owned_ids),
                ReconciliationMatch.id.in_(
                    select(ReconciliationMatchJournalEntry.match_id).where(
                        ReconciliationMatchJournalEntry.journal_entry_id.in_(entries_to_void)
                    )
                ),
            ),
            ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        .order_by(ReconciliationMatch.id)
        .with_for_update(of=ReconciliationMatch)
    )
    matches = list(result.scalars().all())
    for match in matches:
        match.status = ReconciliationStatus.SUPERSEDED
        match.version += 1
    await db.flush()
    logger.info("Released reconciliation dispositions", released=len(matches), reason=reason)
    return len(matches)


async def void_entry_releasing_dispositions(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_id: UUID,
    reason: str,
    base_currency: str | None = None,
) -> tuple[JournalEntryLike, int]:
    """Void one posted or reconciled entry that the user chose, with what rests on it.

    Every live match that uses the entry is superseded, so no match keeps a claim on a void entry. The rows of
    those matches, and the row that the entry was posted from, are marked ``RELEASED_BY_VOID``: the matching
    run may match them to another entry, but never posts them. A linked FX settlement is voided too.
    Return the reversal entry and the number of released matches.

    An entry that the books took back is refused: its void would change nothing now, and lose the row on the day
    when the other statement goes.
    """
    from src.ledger import void_journal_entry, void_linked_fx_settlement_entries

    if await is_taken_back_as_a_repeat(db, user_id=user_id, entry_id=entry_id):
        raise EntryTakenBackError(
            "Another statement of the account lists this row too, so the books count this entry for nothing. To "
            "remove the payment, void the entry of the other statement. If they are two payments, void the entry "
            '"On another statement too".'
        )
    entry = await get_journal_entry_by_id(db, entry_id)
    matches = list(
        await db.scalars(
            select(ReconciliationMatch)
            .where(
                ReconciliationMatch.journal_entry_ids.contains([str(entry_id)]),
                ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
                ReconciliationMatch.superseded_by_id.is_(None),
            )
            .order_by(ReconciliationMatch.id)
            .with_for_update()
        )
    )
    owned_ids = await filter_owned_atomic_transaction_ids(db, user_id, [match.atomic_txn_id for match in matches])
    released = [match for match in matches if match.atomic_txn_id in owned_ids]
    for match in released:
        match.status = ReconciliationStatus.SUPERSEDED
        match.score_breakdown = {**match.score_breakdown, RELEASED_BY_VOID: 1.0}
        match.version += 1
    # The row that the entry was posted from may have none of these matches (statement approval writes none).
    source_id = entry.source_id if entry is not None else None
    if source_id is not None and source_id not in {match.atomic_txn_id for match in released}:
        if await filter_owned_atomic_transaction_ids(db, user_id, [source_id]):
            db.add(
                ReconciliationMatch(
                    atomic_txn_id=source_id,
                    journal_entry_ids=[str(entry_id)],
                    status=ReconciliationStatus.SUPERSEDED,
                    score_breakdown={RELEASED_BY_VOID: 1.0},
                )
            )
    # Matches are written before the entry and its accounts (posting lock order). A refused void raises
    # below, and the request transaction rolls the release back.
    await db.flush()
    reversal = await void_journal_entry(
        db, entry_id, reason=reason, user_id=user_id, allow_reconciled=True, base_currency=base_currency
    )
    await void_linked_fx_settlement_entries(
        db, user_id=user_id, voided_entry_ids=[entry_id], reason=reason, base_currency=base_currency
    )
    return reversal, len(released)


@dataclass(frozen=True, slots=True)
class BatchMatchDecisionResult:
    """Result counts for a batch reconciliation match decision."""

    approved_count: int = 0
    rejected_count: int = 0
    journal_entries_reconciled: int = 0


async def batch_decide_matches(
    db: AsyncSession,
    *,
    user_id: UUID,
    action: Literal["accept", "reject"],
    match_ids: Sequence[UUID],
    run_id: str | None = None,
    min_score: float | None = None,
) -> BatchMatchDecisionResult:
    """Apply a batch accept or reject decision to pending reconciliation matches."""
    if action == "accept":
        if await has_unresolved_checks(db, user_id, run_id=run_id):
            raise UnresolvedConsistencyChecksError("Cannot batch approve while there are unresolved consistency checks")
        if not match_ids:
            return BatchMatchDecisionResult()
        cand_txn_ids = (
            (
                await db.execute(
                    select(ReconciliationMatch.atomic_txn_id).where(
                        ReconciliationMatch.id.in_(match_ids),
                        ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
                    )
                )
            )
            .scalars()
            .all()
        )
        owned_txn_ids = await filter_owned_atomic_transaction_ids(db, user_id, cand_txn_ids)
        if owned_txn_ids:
            query = (
                select(ReconciliationMatch)
                .where(
                    ReconciliationMatch.id.in_(match_ids),
                    ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
                    ReconciliationMatch.atomic_txn_id.in_(owned_txn_ids),
                )
                .order_by(ReconciliationMatch.id)
                .with_for_update(of=ReconciliationMatch)
            )
            if run_id:
                query = query.where(ReconciliationMatch.run_id == run_id)
            if min_score is not None:
                query = query.where(ReconciliationMatch.match_score >= min_score)
            matches = list((await db.execute(query)).scalars().all())
        else:
            matches = []
        reconciled = await accept_pending_matches(db, matches, user_id=user_id)
        return BatchMatchDecisionResult(
            approved_count=len(matches),
            rejected_count=0,
            journal_entries_reconciled=reconciled,
        )

    if not match_ids:
        return BatchMatchDecisionResult()
    cand_txn_ids = (
        (
            await db.execute(
                select(ReconciliationMatch.atomic_txn_id).where(
                    ReconciliationMatch.id.in_(match_ids),
                    ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
                )
            )
        )
        .scalars()
        .all()
    )
    owned_txn_ids = await filter_owned_atomic_transaction_ids(db, user_id, cand_txn_ids)
    if not owned_txn_ids:
        return BatchMatchDecisionResult()
    reject_query = (
        select(ReconciliationMatch)
        .where(
            ReconciliationMatch.id.in_(match_ids),
            ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
            ReconciliationMatch.atomic_txn_id.in_(owned_txn_ids),
        )
        .order_by(ReconciliationMatch.id)
        .with_for_update(of=ReconciliationMatch)
    )
    if run_id:
        reject_query = reject_query.where(ReconciliationMatch.run_id == run_id)
    matches = list((await db.execute(reject_query)).scalars().all())
    for match in matches:
        match.status = ReconciliationStatus.REJECTED
        match.version += 1
    return BatchMatchDecisionResult(
        approved_count=0,
        rejected_count=len(matches),
        journal_entries_reconciled=0,
    )


async def get_stage2_queue(
    db: AsyncSession,
    user_id: UUID,
    run_id: str | None = None,
) -> list[ReconciliationMatch]:
    """Return matches pending Stage 2 review for a user."""
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return []
    query = (
        select(ReconciliationMatch)
        .where(
            ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
            ReconciliationMatch.atomic_txn_id.in_(user_txn_ids),
        )
        .limit(50)
    )
    if run_id:
        query = query.where(ReconciliationMatch.run_id == run_id)

    result = await db.execute(query)
    return list(result.scalars().all())
