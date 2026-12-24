"""Money that moves between two accounts of a user is one event, although each account's statement shows a row.

One entry holds the event. The row of one account posts it, and the row of the other account is covered by a match to
it (``phases/counterpart.py``). Code decides what is strict: the same amount and currency, the same account moved the
same way, a date within the matching window, and one row for each side. What the money means was decided by whoever
named the other account in the entry: a person or the model.

The order of the two rows does not matter. When the first row was booked before anything named the other account, its
entry is a stand-in (``base/stand_in.py``). The entry that names it replaces the stand-in.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    AccountLike,
    AccountType,
    Direction,
    JournalEntryLike,
    mark_journal_entries_reconciled_by_ids,
    void_journal_entry,
    void_linked_fx_settlement_entries,
)
from src.observability import get_logger
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.base.stand_in import is_stand_in_account
from src.reconciliation.extension.config import load_reconciliation_config
from src.reconciliation.extension.entry_reads import entry_bank_side_amount
from src.reconciliation.extension.matching import sync_reconciliation_matches_journal_entry_links_batch
from src.reconciliation.extension.repository import SqlReconciliationRepository
from src.reconciliation.extension.scoring import score_description
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids
from src.reconciliation.orm.reconciliation import DispositionKind, ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

_BALANCE_SHEET = (AccountType.ASSET, AccountType.LIABILITY)


def closeness(row_date: date, entry_date: date, row_text: str | None, memo: str | None) -> tuple[int, float]:
    """Order the candidates of one event: the nearest date first, then the more alike text."""
    return abs((row_date - entry_date).days), -score_description(row_text or "", memo or "")


async def cover_row(
    db: AsyncSession,
    *,
    repository: ReconciliationRepository,
    user_id: UUID,
    txn_id: UUID,
    entry: JournalEntryLike,
    breakdown: dict[str, float | str],
) -> ReconciliationMatch:
    """Record that ``entry`` already holds the money of the row ``txn_id``."""
    match = ReconciliationMatch(
        atomic_txn_id=txn_id,
        journal_entry_ids=[str(entry.id)],
        match_score=100,
        score_breakdown={"counterpart": 100.0, **breakdown},
        status=ReconciliationStatus.AUTO_ACCEPTED,
        disposition_kind=DispositionKind.JOURNAL_MATCH,
    )
    await repository.add_match(match)
    await mark_journal_entries_reconciled_by_ids(
        db, user_id=user_id, entry_ids=[entry.id], promote_source_type=JournalEntrySourceType.AUTO_MATCHED
    )
    return match


def _other_sides(entry: JournalEntryLike, own_account_id: UUID) -> set[tuple[UUID, str, str]]:
    """Each other balance-sheet account that ``entry`` moves, as the row of that account would show it."""
    return {
        (line.account_id, "IN" if line.direction == Direction.DEBIT else "OUT", line.currency)
        for line in entry.lines
        if line.account_id != own_account_id
        and line.account is not None
        and line.account.type in _BALANCE_SHEET
        and line.account.code != PROCESSING_ACCOUNT_CODE
    }


def _is_stand_in(entry: JournalEntryLike, account_id: UUID) -> bool:
    others = [line for line in entry.lines if line.account_id != account_id]
    return bool(others) and all(is_stand_in_account(line.account) for line in others)


async def replace_stand_in_bookings(
    db: AsyncSession,
    *,
    user_id: UUID,
    entries: Sequence[JournalEntryLike],
    counter_accounts: Sequence[AccountLike | None],
) -> int:
    """After rows were posted: give each other account's stand-in way to the entry that now names that account.

    ``entries`` were just posted from statement rows, against ``counter_accounts``. Where the row of such an account
    was booked before as income, expense or money in transit, that booking is voided and the row is covered by the
    new entry, so the account holds the money once. Return the number of rows that changed.
    """
    if not any(account is not None and account.type in _BALANCE_SHEET for account in counter_accounts):
        return 0
    repository = SqlReconciliationRepository(db)
    window = timedelta(days=load_reconciliation_config().date_days)
    dates = [entry.entry_date for entry in entries]
    candidates = await repository.list_journal_candidates(
        user_id=user_id,
        start_date=min(dates) - window,
        end_date=max(dates) + window,
        include_transfer_legs=True,
    )
    claims = await repository.load_entry_claims(user_id=user_id, entries=candidates)
    paired = await paired_transfer_entry_ids(db, user_id=user_id)
    posted_ids = {entry.id for entry in entries}
    # The entries that rows other than these posted, under the account of their row.
    booked: dict[UUID, list[tuple[JournalEntryLike, UUID]]] = {}
    for candidate in candidates:
        source = claims.posted_from.get(str(candidate.id))
        # A booking that another row is matched to stays: voiding it would leave that row without its entry.
        if source is None or str(candidate.id) in claims.matched:
            continue
        if candidate.id not in posted_ids and candidate.id not in paired:
            booked.setdefault(source[1], []).append((candidate, source[0]))

    pairs: list[tuple[tuple[int, float], str, str, JournalEntryLike, UUID, JournalEntryLike, UUID]] = []
    for new in (candidate for candidate in candidates if candidate.id in posted_ids):
        source = claims.posted_from.get(str(new.id))
        if source is None:
            continue
        for account_id, direction, currency in _other_sides(new, source[1]):
            amount = entry_bank_side_amount(new, direction, currency=currency, account_id=account_id)
            if amount <= Decimal("0"):
                continue
            for old, txn_id in booked.get(account_id, []):
                if (
                    abs((new.entry_date - old.entry_date).days) <= window.days
                    and entry_bank_side_amount(old, direction, currency=currency, account_id=account_id) == amount
                    and _is_stand_in(old, account_id)
                ):
                    order = closeness(old.entry_date, new.entry_date, old.memo, new.memo)
                    pairs.append((order, str(txn_id), str(new.id), new, account_id, old, txn_id))

    matches: list[ReconciliationMatch] = []
    replaced: set[UUID] = set()
    for *_order, new, account_id, old, txn_id in sorted(pairs, key=lambda pair: pair[:3]):
        if txn_id in replaced or not claims.is_free(new, account_id, txn_id):
            continue
        # Lock the row before its booking changes. Its own match, if it has one, is the stand-in itself: a row
        # that something else holds keeps what it has.
        held = await repository.claim_transaction_for_decision(txn_id)
        if held is not None and held.journal_entry_ids != [str(old.id)]:
            continue
        replaced.add(txn_id)
        claims.hold([str(new.id)], account_id)
        if held is not None:
            held.status = ReconciliationStatus.SUPERSEDED
            held.version += 1
            await db.flush()
        reason = "The other account's statement row holds this money"
        await void_journal_entry(db, old.id, reason=reason, user_id=user_id, allow_reconciled=True)
        await void_linked_fx_settlement_entries(db, user_id=user_id, voided_entry_ids=[old.id], reason=reason)
        match = await cover_row(
            db,
            repository=repository,
            user_id=user_id,
            txn_id=txn_id,
            entry=new,
            breakdown={"replaced_entry_id": str(old.id)},
        )
        if held is not None:
            await db.flush()
            held.superseded_by_id = match.id
        matches.append(match)

    if matches:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(db, matches, user_id=user_id)
        logger.info("Stand-in bookings replaced", user_id=str(user_id), rows=len(matches))
    return len(matches)


__all__ = ["closeness", "cover_row", "replace_stand_in_bookings"]
