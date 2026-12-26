"""Once for each user whose books the old path made: void its entries and work the books out from the rows.

What a person said of a row stays their word. An entry that no rows can work out again stays, and a second run
finds nothing to do. The file goes when production has run it.
"""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.book import BookRow, Category, lock_book, payer, read_book_rows, say
from src.book.orm.tables import Resolution
from src.composition import compose_statement_posting_dependencies, rebuild_books
from src.extraction import (
    BankStatementStatus,
    TransactionDirection,
    book_read_statement,
    judge_new_payers,
    read_statement_rows,
)
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.identity import get_effective_base_currency
from src.ledger import AccountType, get_or_create_processing_account, void_journal_entries
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter
from src.observability import get_logger
from src.old_tables import ClassificationStatus, TransactionClassification

logger = get_logger(__name__)
_Key = tuple[object, ...]
_ASKED_BY_THE_OLD_PATH = ("Economic review required:", "Statement period overlaps")


async def _void_old_entries(db: AsyncSession, user_id: UUID) -> int | None:
    """Void what the old path booked on the accounts of the statements. None when an earlier start did it.

    An entry stays when it also moves an account that no rows can work out again: one of a file that has no stored
    rows, or, in an entry of the system such as an opening balance, an account without statements.
    """
    base = await get_effective_base_currency(db, user_id=user_id)
    rows, printed = await read_statement_rows(db, user_id)
    accounts = {of.account_id for of in (*rows, *printed)}
    accounts |= {(await get_or_create_processing_account(db, user_id, currency=base)).id}
    without_rows = set(
        await db.scalars(
            select(StatementSummary.account_id).where(
                StatementSummary.user_id == user_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                StatementSummary.current_extraction_result_id.is_(None),
            )
        )
    )
    lines = await db.execute(
        select(JournalEntry.id, JournalEntry.source_type, Account.id, Account.type)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_type.in_((*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM)),
            active_journal_entry_filter(JournalEntry),
        )
    )
    old, stays, of_files = set[UUID](), set[UUID](), set[UUID]()
    for entry_id, source_type, account_id, kind in lines:
        if source_type in STATEMENT_SOURCE_TYPES:
            of_files.add(entry_id)
        if account_id in accounts:
            old.add(entry_id)
        elif source_type is JournalEntrySourceType.SYSTEM and kind in (AccountType.ASSET, AccountType.LIABILITY):
            stays.add(entry_id)
        if account_id in without_rows:
            stays.add(entry_id)
    # An earlier start did it: no entry of a file is left to void, and the book is made.
    book = select(JournalEntry.id).where(
        JournalEntry.user_id == user_id, JournalEntry.source_type == JournalEntrySourceType.BOOK
    )
    of_book = select(Resolution.row_id).where(Resolution.user_id == user_id)
    if not (old - stays) & of_files and await db.scalar(select(book.exists() | of_book.exists())):
        return None
    reason = "The books are worked out from the rows of the statements"
    await void_journal_entries(db, old - stays, reason, user_id, base_currency=base, allow_reconciled=True)
    return len(old - stays)


async def _words_of_the_person(db: AsyncSession, user_id: UUID) -> dict[_Key, Category]:
    """What a person corrected or accepted in the old path, by the facts of the row. The newest answer of a row counts."""
    answers = await db.execute(
        select(AtomicTransaction, TransactionClassification.tags)
        .join(TransactionClassification, TransactionClassification.atomic_txn_id == AtomicTransaction.id)
        .where(
            AtomicTransaction.user_id == user_id,
            TransactionClassification.status.in_((ClassificationStatus.APPLIED, ClassificationStatus.DRAFT)),
        )
        .order_by(TransactionClassification.created_at.desc())
    )
    newest: dict[UUID, tuple[AtomicTransaction, dict]] = {}
    for row, tags in answers:
        if tags and tags.get("category"):
            newest.setdefault(row.id, (row, tags))
    return {
        (row.txn_date, row.direction is TransactionDirection.IN, row.amount, row.currency, payer(row.description)): (
            Category(tags["category"])
        )
        for row, tags in newest.values()
        if tags.get("corrected_by_user") is True
        or (tags.get("accepted_by_user") is True and tags.get("filled_by_default") is not True)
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


async def _convert(db: AsyncSession, user_id: UUID) -> bool:
    await lock_book(db, user_id)
    voided = await _void_old_entries(db, user_id)
    if voided is None:
        return False
    words = await _words_of_the_person(db, user_id)
    await rebuild_books(db, user_id)
    if await _say_again(db, user_id, words):
        await rebuild_books(db, user_id)
    await db.commit()
    logger.info("old_books.converted", user_id=str(user_id), voided=voided, words=len(words))
    return True


async def convert_old_books(session_maker: async_sessionmaker[AsyncSession]) -> None:
    """Runs beside the app when it starts. Until a user's turn comes, their old entries stand and count once."""
    async with session_maker() as db:
        users = list(
            await db.scalars(
                select(JournalEntry.user_id)
                .where(JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES), active_journal_entry_filter(JournalEntry))
                .distinct()
            )
        )
    for user_id in users:
        try:
            async with session_maker() as db:
                converted = await _convert(db, user_id)
            if converted:
                await judge_new_payers(session_maker, user_id, compose_statement_posting_dependencies())
        except Exception:
            # The old entries of this user stand, and the next start tries again.
            logger.exception("old_books.not_converted", user_id=str(user_id))
    await _book_waiting_files(session_maker)


async def _book_waiting_files(session_maker: async_sessionmaker[AsyncSession]) -> None:
    """A file that waited for an approval goes into the books without anybody touching it."""
    async with session_maker() as db:
        # Nobody approves a file any more, and two files may list the same days.
        asks = or_(*(StatementSummary.validation_error.like(f"{old}%") for old in _ASKED_BY_THE_OLD_PATH))
        await db.execute(update(StatementSummary).where(asks).values(validation_error=None))
        await db.commit()
        waiting = (
            await db.execute(
                select(StatementSummary.id, StatementSummary.user_id)
                .where(StatementSummary.status == BankStatementStatus.PARSED)
                .order_by(StatementSummary.created_at)
            )
        ).all()
    dependencies = compose_statement_posting_dependencies()
    for statement_id, user_id in waiting:
        try:
            async with session_maker() as db:
                await book_read_statement(db, statement_id, user_id, dependencies=dependencies)
                await db.commit()
        except Exception:
            # It stays as it is, and the next start tries again.
            logger.exception("old_books.not_booked", statement_id=str(statement_id))
    for user_id in {user_id for _, user_id in waiting}:
        await judge_new_payers(session_maker, user_id, dependencies)
