"""How a new journal entry is written: by a person's hand, or by a command of the system."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.ledger.base.validators import ValidationError
from src.ledger.extension.repository import EntryDraft, create_journal_entries, post_journal_entry
from src.ledger.orm.journal import JournalEntry, JournalEntryStatus, JournalLine

__all__ = ["submit_manual_journal_entry", "submit_system_journal_entry"]

_LINE_FIELDS = ("account_id", "direction", "amount", "currency", "fx_rate", "event_type", "tags")


def _normalized_lines_data(lines_data: list[dict], *, base_currency: str) -> list[dict]:
    return [{**line, "currency": str(line.get("currency") or base_currency).upper()} for line in lines_data]


def _at_column_scale(value: Decimal, column: object) -> Decimal:
    """Return ``value`` quantized to column scale without rounding, or raise (#2539)."""
    scale = column.type.scale  # type: ignore[attr-defined]
    stored = value.quantize(Decimal(1).scaleb(-scale))
    if stored != value:
        raise ValidationError(f"{column.key} {value} has more than {scale} decimal places")  # type: ignore[attr-defined]
    return stored


def _at_stored_scale(lines_data: list[dict]) -> list[dict]:
    scaled = []
    for line in lines_data:
        stored = {**line, "amount": _at_column_scale(line["amount"], JournalLine.amount)}
        if line.get("fx_rate") is not None:
            stored["fx_rate"] = _at_column_scale(line["fx_rate"], JournalLine.fx_rate)
        scaled.append(stored)
    return scaled


async def submit_manual_journal_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines_data: list[dict],
    base_currency: str,
) -> JournalEntry:
    """Create the draft of an entry that a person typed.

    A request that is sent twice makes one entry: while an entry of the same day, memo and lines is not void, it is
    the answer.
    """
    lines = _at_stored_scale(_normalized_lines_data(lines_data, base_currency=base_currency))
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"manual-entry:{user_id}:{entry_date}:{memo}", 0)))
    )
    same_day = await db.scalars(
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines))
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_type == JournalEntrySourceType.MANUAL,
            JournalEntry.entry_date == entry_date,
            JournalEntry.memo == memo,
            JournalEntry.status != JournalEntryStatus.VOID,
        )
    )
    wanted = [tuple(line.get(name) for name in _LINE_FIELDS) for line in lines]
    for entry in same_day:
        if [tuple(getattr(line, name) for name in _LINE_FIELDS) for line in entry.lines] == wanted:
            return entry
    draft = EntryDraft(entry_date, memo, lines, JournalEntrySourceType.MANUAL, source_id=None)
    [entry] = await create_journal_entries(db, user_id, [draft], base_currency=base_currency)
    return entry


async def submit_system_journal_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines_data: list[dict],
    base_currency: str,
    source_id: UUID | None = None,
) -> JournalEntry:
    """Write and post an entry that the system derives from a fact, such as a trade or an opening balance."""
    lines = _normalized_lines_data(lines_data, base_currency=base_currency)
    draft = EntryDraft(entry_date, memo, lines, JournalEntrySourceType.SYSTEM, source_id)
    [entry] = await create_journal_entries(db, user_id, [draft], base_currency=base_currency)
    return await post_journal_entry(db, entry, user_id, base_currency=base_currency)
