"""Persist and read the starting stock of accounts."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Select, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.ledger.base.opening import OpeningPosition
from src.ledger.base.processing import TRANSFER_OPENING_EVENT_TYPE
from src.ledger.extension.account_service import OPENING_BALANCE_EQUITY_CODE
from src.ledger.orm.account import Account, AccountType
from src.ledger.orm.journal import (
    Direction,
    JournalEntry,
    JournalEntryAuthorityState,
    JournalEntryStatus,
    JournalLine,
    active_journal_entry_filter,
)
from src.ledger.orm.opening_position import OpeningPositionRecord


async def record_opening_position(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    effective_date: date,
    amount: Decimal,
    currency: str,
    fx_rate: Decimal | None,
    journal_entry_id: UUID | None,
) -> OpeningPositionRecord:
    versions = (
        (await db.execute(select(OpeningPositionRecord.version).where(OpeningPositionRecord.account_id == account_id)))
        .scalars()
        .all()
    )
    record = OpeningPositionRecord(
        user_id=user_id,
        account_id=account_id,
        version=max(versions, default=0) + 1,
        effective_date=effective_date,
        amount=amount,
        currency=currency,
        fx_rate=fx_rate,
        journal_entry_id=journal_entry_id,
    )
    db.add(record)
    await db.flush()
    return record


def _entries_without_record(*, user_id: UUID, as_of: date, excluded_entry_ids: set[UUID]) -> Select:
    """The opening entries of the book, and the opening balances that were stated before there were records.

    The old path wrote the latter as anchored system entries against Opening Balance Equity. A transfer
    settlement of that path could move the same account and states no opening.
    """
    stated = (
        select(JournalEntry.id)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
            JournalEntry.decision_authority_state == JournalEntryAuthorityState.ANCHORED,
            Account.is_system.is_(True),
            Account.code == OPENING_BALANCE_EQUITY_CODE,
            JournalLine.event_type.is_distinct_from(TRANSFER_OPENING_EVENT_TYPE),
        )
    )
    of_book = (
        select(JournalEntry.id)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .where(JournalEntry.user_id == user_id, JournalEntry.source_type == JournalEntrySourceType.BOOK)
        .where(JournalLine.event_type == "opening_balance")
    )
    query = select(JournalEntry).where(
        JournalEntry.id.in_(union_all(stated, of_book)),
        JournalEntry.entry_date <= as_of,
        active_journal_entry_filter(JournalEntry),
    )
    if excluded_entry_ids:
        query = query.where(JournalEntry.id.not_in(excluded_entry_ids))
    return query


async def list_opening_positions(db: AsyncSession, *, user_id: UUID, as_of: date) -> tuple[OpeningPosition, ...]:
    """The starting stock of each account on or before ``as_of``. A voided entry gives no position."""
    records = await db.execute(
        select(OpeningPositionRecord, JournalEntry.status)
        .outerjoin(JournalEntry, JournalEntry.id == OpeningPositionRecord.journal_entry_id)
        .where(OpeningPositionRecord.user_id == user_id, OpeningPositionRecord.effective_date <= as_of)
        .order_by(OpeningPositionRecord.version.desc())
    )
    latest_records = {}
    for row, entry_status in records:
        # A voided latest version ends that account's initialized position. Do
        # not resurrect an older version or an older journal entry.
        latest_records.setdefault(row.account_id, (row, entry_status))
    seen = set(latest_records)
    entry_ids = {row.journal_entry_id for row, _ in latest_records.values() if row.journal_entry_id}
    positions = [
        OpeningPosition(row.account_id, row.effective_date, row.amount, row.currency, row.fx_rate, row.journal_entry_id)
        for row, entry_status in latest_records.values()
        if entry_status != JournalEntryStatus.VOID
    ]
    entries: Sequence[JournalEntry] = (
        (
            await db.execute(
                _entries_without_record(user_id=user_id, as_of=as_of, excluded_entry_ids=entry_ids).options(
                    selectinload(JournalEntry.lines).selectinload(JournalLine.account)
                )
            )
        )
        .scalars()
        .all()
    )
    for entry in entries:
        if entry.source_type is JournalEntrySourceType.BOOK:
            positions += [
                OpeningPosition(
                    line.account_id,
                    entry.entry_date,
                    line.amount if (line.direction is Direction.DEBIT) == (kind is AccountType.ASSET) else -line.amount,
                    line.currency,
                    line.fx_rate,
                    entry.id,
                    from_rows=True,
                )
                for line in entry.lines
                for kind in [line.account.type]
                if kind in (AccountType.ASSET, AccountType.LIABILITY)
            ]
            continue
        for line in entry.lines:
            acct = line.account
            if acct.user_id != user_id or acct.is_system or acct.id in seen:
                continue
            normal = Direction.DEBIT if acct.type in (AccountType.ASSET, AccountType.EXPENSE) else Direction.CREDIT
            amount = line.amount if line.direction == normal else -line.amount
            positions.append(OpeningPosition(acct.id, entry.entry_date, amount, line.currency, line.fx_rate, entry.id))
            seen.add(acct.id)
    return tuple(positions)


async def has_opening_position_journal(db: AsyncSession, *, user_id: UUID, journal_entry_id: UUID) -> bool:
    """Return True when an OpeningPositionRecord points at the given journal entry."""
    return (
        await db.scalar(
            select(OpeningPositionRecord.id)
            .where(OpeningPositionRecord.user_id == user_id, OpeningPositionRecord.journal_entry_id == journal_entry_id)
            .limit(1)
        )
    ) is not None
