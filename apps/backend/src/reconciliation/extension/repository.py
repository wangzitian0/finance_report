"""AsyncSession adapter for the reconciliation repository port."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date
from uuid import UUID

from sqlalchemy import ColumnElement, Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.extraction import (
    AtomicTransactionView,
    get_atomic_transactions_by_ids,
    list_effective_atomic_transactions,
    lock_atomic_transaction,
    lock_atomic_transactions,
    resolve_custody_accounts_for_transactions,
)
from src.ledger import (
    JournalEntryLike,
    JournalEntryStatus,
    list_owned_journal_entries_by_ids,
    list_journal_match_candidates,
    posted_statement_source_ids_subquery,
)
from src.reconciliation.base.entry_claims import EntryClaims
from src.reconciliation.base.repository import RELEASED_BY_VOID, ReconciliationRepository
from src.reconciliation.orm.reconciliation import (
    DispositionKind,
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationStatus,
)


def posted_statement_source_ids(user_id: UUID) -> Select:
    """Select statement transaction IDs that already have a live statement-posted journal entry."""
    return posted_statement_source_ids_subquery(user_id, source_types=STATEMENT_SOURCE_TYPES)


async def void_released_txn_ids(db: AsyncSession, txn_ids: Sequence[UUID]) -> set[UUID]:
    """The rows that a user's void released. No automatic step posts them: only a person's decision does."""
    rows = await db.scalars(
        select(ReconciliationMatch.atomic_txn_id).where(
            ReconciliationMatch.atomic_txn_id.in_(txn_ids),
            ReconciliationMatch.score_breakdown.has_key(RELEASED_BY_VOID),
        )
    )
    return set(rows)


def _live_journal_match() -> tuple[ColumnElement[bool], ...]:
    """A match that holds its journal entry: a suggestion or an accepted match, not rejected or replaced."""
    return (
        ReconciliationMatch.disposition_kind == DispositionKind.JOURNAL_MATCH,
        ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
        ReconciliationMatch.superseded_by_id.is_(None),
    )


def _accepted_matches(of: ColumnElement[bool]) -> Select[tuple[UUID, UUID]]:
    """Select each row that has an accepted match, with each entry of that match."""
    return (
        select(ReconciliationMatch.atomic_txn_id, ReconciliationMatchJournalEntry.journal_entry_id)
        .join(ReconciliationMatchJournalEntry, ReconciliationMatchJournalEntry.match_id == ReconciliationMatch.id)
        .where(
            of,
            ReconciliationMatch.status.in_((ReconciliationStatus.AUTO_ACCEPTED, ReconciliationStatus.ACCEPTED)),
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        .order_by(ReconciliationMatchJournalEntry.journal_entry_id)
    )


async def rows_matched_with_entries(db: AsyncSession, entry_ids: Collection[UUID]) -> set[tuple[UUID, UUID]]:
    """Each of the entries, with a row that an accepted match holds it for."""
    matched = await db.execute(_accepted_matches(ReconciliationMatchJournalEntry.journal_entry_id.in_(entry_ids)))
    return {(entry_id, txn_id) for txn_id, entry_id in matched}


async def entries_that_stand_for_rows(
    db: AsyncSession, txn_ids: Collection[UUID], *, user_id: UUID
) -> dict[UUID, UUID]:
    """For each row that needs no entry of its own: the entry it was matched with, or itself when a void settled it.

    A void of an entry that came from a statement settles each row that it held: the row that it was posted from and
    the rows matched with it, such as the receipt of a payment on the bill of the card. A void of an entry that a
    person typed in says nothing about the rows: another statement may still book their event.
    """
    matched = await db.execute(_accepted_matches(ReconciliationMatch.atomic_txn_id.in_(txn_ids)))
    released = (
        await db.execute(
            select(ReconciliationMatch.atomic_txn_id, ReconciliationMatch.journal_entry_ids).where(
                ReconciliationMatch.atomic_txn_id.in_(txn_ids),
                ReconciliationMatch.score_breakdown.has_key(RELEASED_BY_VOID),
            )
        )
    ).all()
    entries = await list_owned_journal_entries_by_ids(
        db, user_id=user_id, entry_ids={UUID(entry_id) for _txn_id, entry_ids in released for entry_id in entry_ids}
    )
    of_a_statement = {
        str(entry.id)
        for entry in entries
        if entry.status == JournalEntryStatus.VOID and entry.source_type not in HAND_RECORDED
    }
    voided = {txn_id for txn_id, entry_ids in released if not of_a_statement.isdisjoint(entry_ids)}
    return {txn_id: txn_id for txn_id in voided} | {txn_id: entry_id for txn_id, entry_id in matched}


async def statement_account_ids(
    db: AsyncSession, transactions: Sequence[AtomicTransactionView], *, user_id: UUID
) -> dict[UUID, UUID]:
    """The account of each row's statement, where that account holds the row's currency."""
    accounts = await resolve_custody_accounts_for_transactions(db, transactions, user_id=user_id)
    return {
        txn.id: account.id
        for txn in transactions
        if (account := accounts.get(txn.id)) is not None and account.currency.upper() == txn.currency.upper()
    }


# The entries a person typed in: nothing ties one to a statement row, so it can be that row.
HAND_RECORDED = (JournalEntrySourceType.MANUAL,)


async def rows_awaiting_a_match_decision(db: AsyncSession, user_id: UUID, txn_ids: Sequence[UUID]) -> set[UUID]:
    """The rows that a hand-recorded entry may already hold: a suggestion that no person has answered.

    Posting such a row books the money a second time if the two are one. A person decides first: accept or reject the
    suggestion, or void the entry.
    """
    suggested = (
        await db.execute(
            select(ReconciliationMatch.atomic_txn_id, ReconciliationMatchJournalEntry.journal_entry_id)
            .join(ReconciliationMatchJournalEntry, ReconciliationMatchJournalEntry.match_id == ReconciliationMatch.id)
            .where(
                ReconciliationMatch.atomic_txn_id.in_(txn_ids),
                ReconciliationMatch.status == ReconciliationStatus.PENDING_REVIEW,
                ReconciliationMatch.superseded_by_id.is_(None),
            )
        )
    ).all()
    entries = await list_owned_journal_entries_by_ids(
        db, user_id=user_id, entry_ids={entry_id for _txn_id, entry_id in suggested}
    )
    by_hand = {
        entry.id for entry in entries if entry.source_type in HAND_RECORDED and entry.status != JournalEntryStatus.VOID
    }
    return {txn_id for txn_id, entry_id in suggested if entry_id in by_hand}


class SqlReconciliationRepository(ReconciliationRepository):
    """SQLAlchemy adapter implementing reconciliation read/write operations."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def list_pending_transactions(
        self,
        user_id: UUID,
        limit: int | None = None,
        *,
        include_pending_stage1: bool = True,
    ) -> list[AtomicTransactionView]:
        # Rejected suggestions are deliberately not retried automatically: the
        # manual unmatched queue owns recovery without overturning human review.
        subquery = select(ReconciliationMatch.atomic_txn_id).where(
            ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        # The matcher reads rows of statements in Stage-1 review also: an approval waits for its suggestions.
        return await list_effective_atomic_transactions(
            self._db,
            user_id,
            include_pending_stage1=include_pending_stage1,
            exclude_subqueries=(subquery, posted_statement_source_ids(user_id)),
            order_by="txn_date",
            limit=limit,
        )

    async def list_journal_candidates(
        self,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        source_types: Sequence[JournalEntrySourceType] | None = None,
    ) -> list[JournalEntryLike]:
        matched_entry_ids = (
            select(ReconciliationMatchJournalEntry.journal_entry_id)
            .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id)
            .where(*_live_journal_match())
        )
        return await list_journal_match_candidates(
            self._db,
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            matched_entry_ids_query=matched_entry_ids,
            source_types=source_types,
        )

    async def load_entry_claims(self, *, user_id: UUID, entries: Sequence[JournalEntryLike]) -> EntryClaims:
        if not entries:
            return EntryClaims()
        matched = (
            await self._db.execute(
                select(ReconciliationMatchJournalEntry.journal_entry_id, ReconciliationMatch.atomic_txn_id)
                .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id)
                .where(
                    ReconciliationMatchJournalEntry.journal_entry_id.in_([entry.id for entry in entries]),
                    *_live_journal_match(),
                )
            )
        ).all()
        sources = {entry.id: entry.source_id for entry in entries if entry.source_id is not None}
        # A source id that names no transaction (an opening balance, a trade) claims nothing.
        transactions = await get_atomic_transactions_by_ids(
            self._db, {txn_id for _, txn_id in matched if txn_id} | set(sources.values()), user_id=user_id
        )
        accounts = await statement_account_ids(self._db, list(transactions.values()), user_id=user_id)
        claims = EntryClaims(
            posted_from={
                str(entry_id): (txn_id, accounts[txn_id]) for entry_id, txn_id in sources.items() if txn_id in accounts
            }
        )
        for entry_id, txn_id in matched:
            claims.hold([str(entry_id)], accounts.get(txn_id))
        return claims

    async def transactions_with_a_match(self, txn_ids: Sequence[UUID]) -> set[UUID]:
        result = await self._db.execute(
            select(ReconciliationMatch.atomic_txn_id).where(
                ReconciliationMatch.atomic_txn_id.in_(txn_ids),
                ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
                ReconciliationMatch.superseded_by_id.is_(None),
            )
        )
        return {txn_id for txn_id in result.scalars().all() if txn_id is not None}

    async def get_active_match(self, txn_id: UUID) -> ReconciliationMatch | None:
        result = await self._db.execute(
            select(ReconciliationMatch).where(
                ReconciliationMatch.atomic_txn_id == txn_id,
                ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
                ReconciliationMatch.superseded_by_id.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def was_released_by_void(self, txn_id: UUID) -> bool:
        return bool(await void_released_txn_ids(self._db, [txn_id]))

    async def _lock_transaction(self, txn_id: UUID) -> None:
        """Lock the immutable source row. A second request waits until the first request ends.

        The lock is FOR NO KEY UPDATE: the insert of a classification answer takes FOR KEY SHARE on this row, and
        FOR UPDATE would make a poster that settles the draft and a classify run wait for each other (#2994).
        """
        await lock_atomic_transaction(self._db, txn_id)

    async def claim_transaction(self, txn_id: UUID) -> ReconciliationMatch | None:
        """Lock the immutable source row before selecting its disposition head."""
        await self._lock_transaction(txn_id)
        return await self.get_active_match(txn_id)

    async def claim_transaction_for_decision(self, txn_id: UUID) -> ReconciliationMatch | None:
        """Lock the source row, then return the match that owns it for a decision of a person.

        The background run keeps the stricter ``claim_transaction``: it must not overturn a rejection.
        A person asks for a new disposition on purpose. A rejected suggestion is history then, as in the
        active match index and in ``submit_reviewed_disposition``.
        """
        await self._lock_transaction(txn_id)
        result = await self._db.execute(
            select(ReconciliationMatch).where(
                ReconciliationMatch.atomic_txn_id == txn_id,
                ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
                ReconciliationMatch.superseded_by_id.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def claim_transactions_for_decision(self, txn_ids: Sequence[UUID]) -> dict[UUID, ReconciliationMatch]:
        """Lock source rows in sorted UUID order and return existing non-rejected matches (#3395)."""
        ids = sorted(set(txn_ids))
        if not ids:
            return {}
        await lock_atomic_transactions(self._db, ids)
        rows = (
            (
                await self._db.execute(
                    select(ReconciliationMatch).where(
                        ReconciliationMatch.atomic_txn_id.in_(ids),
                        ReconciliationMatch.status.notin_(
                            (ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)
                        ),
                        ReconciliationMatch.superseded_by_id.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        return {match.atomic_txn_id: match for match in rows if match.atomic_txn_id is not None}

    async def add_match(self, match: ReconciliationMatch) -> None:
        self._db.add(match)
