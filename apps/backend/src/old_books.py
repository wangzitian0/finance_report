"""Once for each user whose books the old path made: void its entries and work the books out from the rows.

What a person said of a row stays their word. After this no entry of the old path is live, so a second run finds
nothing to do. The file goes when production has run it.
"""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.book import BookRow, Category, payer, read_book_rows, rebuild, say
from src.composition import compose_statement_posting_dependencies
from src.extraction import BankStatementStatus, TransactionDirection, judge_new_payers, read_statement_rows
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.identity import get_effective_base_currency
from src.ledger import get_or_create_processing_account, void_journal_entry
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter
from src.observability import get_logger
from src.reconciliation import classification_suggestions

logger = get_logger(__name__)
_Key = tuple[object, ...]


async def _void_old_entries(db: AsyncSession, user_id: UUID) -> int:
    """Void what the old path booked on the accounts of the statements. An account of a file without rows keeps it."""
    base = await get_effective_base_currency(db, user_id=user_id)
    rows, printed = await read_statement_rows(db, user_id)
    accounts = {of.account_id for of in (*rows, *printed)} - {None}
    accounts |= {(await get_or_create_processing_account(db, user_id, currency=base)).id}
    accounts -= set(
        await db.scalars(
            select(StatementSummary.account_id).where(
                StatementSummary.user_id == user_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                StatementSummary.current_extraction_result_id.is_(None),
            )
        )
    )
    old = await db.scalars(
        select(JournalEntry.id).where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_type.in_((*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM)),
            active_journal_entry_filter(JournalEntry),
            exists().where(JournalLine.journal_entry_id == JournalEntry.id, JournalLine.account_id.in_(accounts)),
        )
    )
    entries = list(old)
    for entry_id in entries:
        await void_journal_entry(
            db,
            entry_id,
            "The books are worked out from the rows of the statements",
            user_id,
            base_currency=base,
            allow_reconciled=True,
        )
    return len(entries)


async def _words_of_the_person(db: AsyncSession, user_id: UUID) -> dict[_Key, Category]:
    """What a person corrected or accepted in the old path, by the facts of the row."""
    rows = {
        row.id: row for row in await db.scalars(select(AtomicTransaction).where(AtomicTransaction.user_id == user_id))
    }
    said = await classification_suggestions(db, list(rows))
    return {
        (row.txn_date, row.direction is TransactionDirection.IN, row.amount, row.currency, payer(row.description)): (
            Category(said[row.id].category)
        )
        for row in rows.values()
        if row.id in said and (said[row.id].corrected or said[row.id].accepted)
    }


async def _say_again(db: AsyncSession, user_id: UUID, words: dict[_Key, Category]) -> bool:
    """Keep the words: on the payer when all of them agree, else on each movement."""
    of_payer: dict[str, list[tuple[BookRow, Category]]] = defaultdict(list)
    for of in await read_book_rows(db, user_id):
        row = of.row
        category = words.get((row.on, row.money_in, row.amount, row.currency, payer(row.text)))
        if category is not None and of.event_id is not None:
            of_payer[of.payer].append((of, category))
    for name, each in of_payer.items():
        if len({category for _, category in each}) == 1:
            await say(db, user_id, name, each[0][1])
        else:
            for of, category in each:
                await say(db, user_id, f"event {of.event_id}", category)
    return bool(of_payer)


async def convert_old_books(session_maker: async_sessionmaker[AsyncSession]) -> None:
    async with session_maker() as db:
        users = list(
            await db.scalars(
                select(JournalEntry.user_id)
                .where(JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES), active_journal_entry_filter(JournalEntry))
                .distinct()
            )
        )
    for user_id in users:
        async with session_maker() as db:
            words = await _words_of_the_person(db, user_id)
            voided = await _void_old_entries(db, user_id)
            await rebuild(db, user_id)
            if await _say_again(db, user_id, words):
                await rebuild(db, user_id)
            await db.commit()
        logger.info("old_books.converted", user_id=str(user_id), voided=voided, words=len(words))
        await judge_new_payers(session_maker, user_id, compose_statement_posting_dependencies())
