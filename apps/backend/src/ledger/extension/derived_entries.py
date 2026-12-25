"""The entries that follow from the statements. They are worked out as a whole, and a changed one is replaced."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.ledger.base.memo import JOURNAL_MEMO_MAX_LENGTH
from src.ledger.base.vocabulary import Direction, JournalEntryStatus
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter


@dataclass(frozen=True, slots=True)
class DerivedLine:
    account_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    rate: Decimal | None = None
    category: str | None = None
    event_type: str | None = None
    # The days that no statement covers, as the reports name them.
    gap: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class DerivedEntry:
    """One entry of the books. The same cause gives the same id."""

    id: UUID
    on: date
    memo: str
    lines: tuple[DerivedLine, ...]
    source: UUID | None


@dataclass(frozen=True, slots=True)
class HandLine:
    """What a person booked on an own account by hand. Money that came in is above zero."""

    account_id: UUID
    on: date
    amount: Decimal


async def lines_by_hand(db: AsyncSession, user_id: UUID, accounts: Collection[UUID]) -> list[HandLine]:
    lines = await db.execute(
        select(JournalLine.account_id, JournalEntry.entry_date, JournalLine.direction, JournalLine.amount)
        .join(JournalEntry, JournalEntry.id == JournalLine.journal_entry_id)
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_type.not_in((JournalEntrySourceType.BOOK, JournalEntrySourceType.FX_REVALUATION)),
            active_journal_entry_filter(JournalEntry),
            JournalLine.account_id.in_(accounts),
        )
        .order_by(JournalEntry.entry_date, JournalLine.id)
    )
    return [
        HandLine(account, on, amount if side is Direction.DEBIT else -amount) for account, on, side, amount in lines
    ]


def _stored(entry: JournalEntry) -> DerivedEntry:
    return DerivedEntry(
        entry.id,
        entry.entry_date,
        entry.memo,
        tuple(
            DerivedLine(
                line.account_id,
                line.direction,
                line.amount,
                line.currency,
                line.fx_rate,
                (line.tags or {}).get("economic_category"),
                line.event_type,
                (line.tags["gap_start"], line.tags["gap_end"]) if line.tags and "gap_start" in line.tags else None,
            )
            for line in entry.lines
        ),
        entry.source_id,
    )


def _tags(line: DerivedLine) -> dict[str, str] | None:
    tags = {"economic_category": line.category} if line.category else {}
    if line.gap:
        tags["gap_start"], tags["gap_end"] = line.gap
    return tags or None


async def replace_derived_entries(db: AsyncSession, user_id: UUID, base: str, entries: Iterable[DerivedEntry]) -> None:
    """Delete what no longer follows from the statements, and add what does. The rest stays as it is."""
    wanted = {entry.id: entry for entry in entries}
    booked = await db.scalars(
        select(JournalEntry)
        .where(JournalEntry.user_id == user_id, JournalEntry.source_type == JournalEntrySourceType.BOOK)
        .options(selectinload(JournalEntry.lines))
        .execution_options(populate_existing=True)
    )
    gone = []
    for entry in list(booked):
        # An entry of another base currency was worked out with other rates.
        if entry.base_currency == base and wanted.get(entry.id) == _stored(entry):
            del wanted[entry.id]
        else:
            gone.append(entry.id)
        db.expunge(entry)
    if gone:
        await db.execute(
            delete(JournalEntry).where(JournalEntry.id.in_(gone)).execution_options(synchronize_session=False)
        )
    if not wanted:
        return
    await db.execute(
        insert(JournalEntry),
        [
            {
                "id": entry.id,
                "user_id": user_id,
                "entry_date": entry.on,
                "memo": entry.memo[:JOURNAL_MEMO_MAX_LENGTH],
                "source_type": JournalEntrySourceType.BOOK,
                "source_id": entry.source,
                "base_currency": base,
                "status": JournalEntryStatus.DRAFT,
            }
            for entry in wanted.values()
        ],
    )
    await db.execute(
        insert(JournalLine),
        [
            {
                "journal_entry_id": entry.id,
                "line_no": number,
                "account_id": line.account_id,
                "direction": line.direction,
                "amount": line.amount,
                "currency": line.currency,
                "fx_rate": line.rate,
                "event_type": line.event_type,
                "tags": _tags(line),
            }
            for entry in wanted.values()
            for number, line in enumerate(entry.lines)
        ],
    )
    await db.execute(
        update(JournalEntry)
        .where(JournalEntry.id.in_(list(wanted)))
        .values(status=JournalEntryStatus.POSTED)
        .execution_options(synchronize_session=False)
    )
