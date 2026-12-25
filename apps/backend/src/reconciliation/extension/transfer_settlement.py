"""Settle the transfers of a book again, after something changed what is in it."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.extraction import (
    TransactionDirection,
    approved_periods_by_account,
    get_atomic_transactions_by_ids,
    rows_on_several_statements,
)
from src.identity import get_effective_base_currency
from src.ledger import LegEvidence, RepeatedRows, settle_open_transfers
from src.reconciliation.base.category_table import TransactionCategory
from src.reconciliation.extension.repository import entries_that_stand_for_rows, rows_matched_with_entries
from src.reconciliation.extension.transaction_classification import POLICY_VERSIONS
from src.reconciliation.extension.transfer_pairs import current_transfer_leg_clauses, live_transfer_pair_clauses
from src.reconciliation.orm.reconciliation import (
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationTransferPair,
    ReconciliationTransferPairLeg,
)

#: The categories of a row that shows money but not what it was for.
_UNNAMED = (TransactionCategory.OTHER_INCOME.value, TransactionCategory.OTHER_EXPENSE.value)
#: Money that paid a loan or bought an investment is not spent, also when no account in the books shows it.
_NOT_SPENT = (TransactionCategory.LOAN_PRINCIPAL.value, TransactionCategory.INVESTMENT_TRADE.value)


async def settle_transfers_of_book(db: AsyncSession, user_id: UUID, *, base_currency: str | None = None) -> set[UUID]:
    """Decide where the other side of each transfer is, from every statement in the books.

    Call it last in each operation that posts or voids a row, or that changes which statements are approved. It
    returns the accounts with statements on which it moved money.
    """
    # Before anything is read: an approval that commits while this one waits is then part of the book.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"transfer-settlement:{user_id}"}
    )

    async def came_in(transaction_ids: set[UUID]) -> set[UUID]:
        rows = await get_atomic_transactions_by_ids(db, transaction_ids, user_id=user_id)
        return {row.id for row in rows.values() if row.direction == TransactionDirection.IN}

    async def evidence(leg_ids: set[UUID]) -> LegEvidence:
        breakdown = ReconciliationMatch.score_breakdown
        # The model gives a bare "Deposit" anything up to 70 as a transfer.
        is_guess = and_(
            breakdown["ai_category"].astext == TransactionCategory.TRANSFER.value,
            ReconciliationMatch.match_score < POLICY_VERSIONS[-1].auto_apply_threshold,
        )
        other_leg, other_entry = aliased(ReconciliationTransferPairLeg), aliased(ReconciliationMatchJournalEntry)
        legs = (
            await db.execute(
                select(
                    ReconciliationMatchJournalEntry.journal_entry_id,
                    other_entry.journal_entry_id.label("paired_with"),
                    or_(breakdown.has_key("user_category"), breakdown["ai_category"].astext.in_(_NOT_SPENT)).label(
                        "is_named"
                    ),
                    breakdown.has_key("user_category").label("is_said_by_a_person"),
                    is_guess.label("is_guess"),
                )
                .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id)
                .outerjoin(
                    ReconciliationTransferPairLeg,
                    ReconciliationTransferPairLeg.disposition_id == ReconciliationMatch.id,
                )
                .outerjoin(
                    ReconciliationTransferPair,
                    and_(
                        ReconciliationTransferPair.id == ReconciliationTransferPairLeg.pair_id,
                        *live_transfer_pair_clauses(),
                    ),
                )
                .outerjoin(
                    other_leg,
                    and_(
                        other_leg.pair_id == ReconciliationTransferPair.id,
                        other_leg.disposition_id != ReconciliationMatch.id,
                    ),
                )
                .outerjoin(other_entry, other_entry.match_id == other_leg.disposition_id)
                .where(ReconciliationMatchJournalEntry.journal_entry_id.in_(leg_ids), *current_transfer_leg_clauses())
            )
        ).all()
        return LegEvidence(
            paired={leg.journal_entry_id: leg.paired_with for leg in legs if leg.paired_with is not None},
            named={leg.journal_entry_id for leg in legs if leg.is_named},
            said_by_a_person={leg.journal_entry_id for leg in legs if leg.is_said_by_a_person},
            guessed={leg.journal_entry_id for leg in legs if leg.is_guess},
        )

    async def covered(transaction_ids: set[UUID]) -> dict[UUID, UUID]:
        return await entries_that_stand_for_rows(db, transaction_ids, user_id=user_id)

    async def matched(entry_ids: set[UUID]) -> set[tuple[UUID, UUID]]:
        return await rows_matched_with_entries(db, entry_ids)

    periods = await approved_periods_by_account(db, user_id)
    touched = await settle_open_transfers(
        db,
        user_id,
        base_currency=base_currency or await get_effective_base_currency(db, user_id=user_id),
        periods_by_account=periods,
        unnamed_categories=_UNNAMED,
        rows_that_came_in=came_in,
        evidence_of_legs=evidence,
        repeated_rows=[
            RepeatedRows(row_ids_by_statement=group.row_ids_by_statement, events=group.events)
            for group in await rows_on_several_statements(db, user_id)
        ],
        covered_rows=covered,
        matched_rows=matched,
    )
    return touched & periods.keys()
