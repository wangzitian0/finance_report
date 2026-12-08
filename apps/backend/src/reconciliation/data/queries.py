"""Read-model projections and ownership lookups for the reconciliation router."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.extraction import (
    AtomicTransactionView,
    BankStatementStatus,
    StatementSummaryView,
    count_effective_atomic_transactions,
    get_atomic_transactions_by_ids,
    get_owned_atomic_transaction,
    get_owned_statement_summary,
    list_effective_atomic_transactions,
    list_effective_atomic_transactions_page,
    list_user_atomic_transaction_ids,
)
from src.ledger import Account, JournalEntry
from src.observability import get_logger
from src.platform import ResourceNotFoundError, get_owned_or_raise, paginate
from src.reconciliation.data.stats import posted_statement_source_ids
from src.reconciliation.extension.entry_reads import entry_total_amount
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ReconciledEntrySummary:
    """Lightweight read projection of a journal entry attached to a reconciliation match."""

    id: UUID
    entry_date: date
    memo: str | None
    status: str
    total_amount: Decimal


def build_entry_summary(entry: JournalEntry) -> ReconciledEntrySummary:
    """Project a loaded ``JournalEntry`` (with lines) into ``ReconciledEntrySummary``."""
    lines = getattr(entry, "lines", None)
    return ReconciledEntrySummary(
        id=entry.id,
        entry_date=entry.entry_date,
        memo=entry.memo,
        status=entry.status.value,
        total_amount=entry_total_amount(entry, currency=lines[0].currency if lines else "SGD"),
    )


async def _excluded_unmatched_txn_ids(db: AsyncSession, user_id: UUID) -> set[UUID]:
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return set()
    return set(
        (
            await db.execute(
                select(ReconciliationMatch.atomic_txn_id).where(
                    ReconciliationMatch.atomic_txn_id.in_(user_txn_ids),
                    ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
                    ReconciliationMatch.superseded_by_id.is_(None),
                    ReconciliationMatch.atomic_txn_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )


async def list_unmatched_transactions(
    db: AsyncSession, user_id: UUID, *, include_pending_stage1: bool = False
) -> list[AtomicTransactionView]:
    """Return unmatched, unposted effective atomic transactions of a user."""
    excluded_ids = await _excluded_unmatched_txn_ids(db, user_id)
    return await list_effective_atomic_transactions(
        db,
        user_id,
        include_pending_stage1=include_pending_stage1,
        exclude_ids=excluded_ids,
        exclude_subqueries=(posted_statement_source_ids(user_id),),
    )


async def load_entry_summaries_for_matches(
    db: AsyncSession, matches: Sequence[ReconciliationMatch], user_id: UUID
) -> dict[str, ReconciledEntrySummary]:
    """Batch-load journal entry summaries referenced by ``matches`` for ``user_id``."""
    if not matches:
        return {}
    entry_ids: set[UUID] = set()
    for match in matches:
        for eid in match.journal_entry_ids or []:
            try:
                entry_ids.add(UUID(eid))
            except ValueError:
                logger.warning("Invalid UUID in journal_entry_ids", match_id=str(match.id), invalid_entry_id=eid)
    if not entry_ids:
        return {}
    return {
        str(e.id): build_entry_summary(e)
        for e in (
            await db.execute(
                select(JournalEntry)
                .where(JournalEntry.id.in_(entry_ids), JournalEntry.user_id == user_id)
                .options(selectinload(JournalEntry.lines))
            )
        )
        .scalars()
        .all()
    }


async def load_transactions_for_matches(
    db: AsyncSession, matches: Sequence[ReconciliationMatch], user_id: UUID | None = None
) -> dict[UUID, AtomicTransactionView]:
    """Batch-load ``AtomicTransactionView`` rows referenced by ``matches``."""
    if not matches:
        return {}
    txn_ids = {m.atomic_txn_id for m in matches}
    return await load_transactions_by_ids(db, txn_ids, user_id=user_id)


async def load_transactions_by_ids(
    db: AsyncSession, txn_ids: set[UUID], *, user_id: UUID | None = None
) -> dict[UUID, AtomicTransactionView]:
    """Batch-load ``AtomicTransactionView`` rows keyed by ID, optionally scoped to ``user_id``."""
    return await get_atomic_transactions_by_ids(db, txn_ids, user_id=user_id)


async def load_journal_entry_summary_by_id(db: AsyncSession, entry_id: UUID) -> ReconciledEntrySummary:
    """Reload one journal entry with its lines and project to ``ReconciledEntrySummary``."""
    entry_with_lines = (
        await db.execute(
            select(JournalEntry).options(selectinload(JournalEntry.lines)).where(JournalEntry.id == entry_id)
        )
    ).scalar_one()
    return build_entry_summary(entry_with_lines)


async def get_active_reconciliation_statement(
    db: AsyncSession, statement_id: UUID, user_id: UUID
) -> StatementSummaryView:
    """Return an owned non-retired statement, or raise ``ResourceNotFoundError``."""
    statement = await get_owned_statement_summary(db, statement_id, user_id)
    if statement.status is BankStatementStatus.RETIRED:
        raise ResourceNotFoundError("Statement not found")
    return statement


async def get_owned_reconciliation_transaction(db: AsyncSession, txn_id: UUID, user_id: UUID) -> AtomicTransactionView:
    """Return an owned ``AtomicTransactionView`` or raise ``ResourceNotFoundError``."""
    txn = await get_owned_atomic_transaction(db, txn_id, user_id, raise_if_missing=True)
    assert txn is not None
    return txn


async def get_owned_adjustment_account(db: AsyncSession, account_id: UUID, user_id: UUID) -> Account:
    """Return an owned ``Account`` or raise ``ResourceNotFoundError``."""
    return await get_owned_or_raise(db, Account, account_id, user_id, name="Account")


async def count_unmatched_transactions(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement: StatementSummaryView | None = None,
) -> int:
    """Count unmatched effective transactions for a user, optionally scoped to one statement."""
    excluded_ids = await _excluded_unmatched_txn_ids(db, user_id)
    return await count_effective_atomic_transactions(
        db,
        user_id,
        statement_id=statement.id if statement is not None else None,
        include_pending_stage1=statement is not None,
        exclude_ids=excluded_ids,
        exclude_subqueries=(posted_statement_source_ids(user_id),),
    )


async def list_reconciliation_matches_page(
    db: AsyncSession,
    *,
    user_id: UUID,
    status: ReconciliationStatus | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[Sequence[ReconciliationMatch], int]:
    """Return one paginated slice of user-owned reconciliation matches."""
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return [], 0
    clauses = [ReconciliationMatch.atomic_txn_id.in_(user_txn_ids)]
    if status is not None:
        clauses.append(ReconciliationMatch.status == status)
    query = select(ReconciliationMatch).where(*clauses)
    return await paginate(db, query, limit=limit, offset=offset, order_by=(ReconciliationMatch.created_at.desc(),))


async def list_unmatched_transactions_page(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[Sequence[AtomicTransactionView], int]:
    """Return one paginated slice of unmatched effective atomic transactions."""
    if statement_id is not None:
        await get_owned_statement_summary(db, statement_id, user_id)
    excluded_ids = await _excluded_unmatched_txn_ids(db, user_id)
    return await list_effective_atomic_transactions_page(
        db,
        user_id,
        statement_id=statement_id,
        include_pending_stage1=statement_id is not None,
        exclude_ids=excluded_ids,
        exclude_subqueries=(posted_statement_source_ids(user_id),),
        limit=limit,
        offset=offset,
    )
