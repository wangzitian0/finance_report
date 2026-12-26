"""The posted entries that a report package lists as its inputs."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger.base.contribution import JournalLineContribution, ResolvedJournalContribution
from src.ledger.orm.account import Account
from src.ledger.orm.journal import (
    JournalEntry,
    JournalEntrySourceType,
    JournalLine,
    active_journal_entry_filter,
)


async def list_journal_contributions(
    db: AsyncSession,
    *,
    user_id: UUID,
    start_date: date,
    end_date: date,
) -> tuple[ResolvedJournalContribution, ...]:
    """The posted entries of the period. The query reads the columns of the contribution, not ORM entities (#2602)."""
    rows = (
        await db.execute(
            select(
                JournalEntry.id,
                JournalEntry.entry_date,
                JournalLine.id,
                Account.id,
                Account.type,
                JournalLine.direction,
                JournalLine.amount,
                JournalLine.currency,
            )
            .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
            .join(Account, Account.id == JournalLine.account_id)
            .where(JournalEntry.user_id == user_id)
            .where(JournalEntry.entry_date >= start_date)
            .where(JournalEntry.entry_date <= end_date)
            .where(active_journal_entry_filter(JournalEntry))
            # An entry of the book follows from the rows of the statements, and the statements are inputs already.
            .where(JournalEntry.source_type != JournalEntrySourceType.BOOK)
            .order_by(JournalEntry.entry_date, JournalEntry.id, JournalLine.id)
        )
    ).all()
    grouped: dict[UUID, tuple[date, list[JournalLineContribution]]] = {}
    for entry_id, entry_date, line_id, account_id, account_type, direction, amount, currency in rows:
        grouped.setdefault(entry_id, (entry_date, []))[1].append(
            JournalLineContribution(
                line_id=line_id,
                account_id=account_id,
                account_type=account_type,
                direction=direction,
                amount=amount,
                currency=currency,
            )
        )
    return tuple(
        ResolvedJournalContribution(entry_id=entry_id, entry_date=entry_date, lines=tuple(lines))
        for entry_id, (entry_date, lines) in grouped.items()
    )
