"""``post_entry`` — post a balanced :class:`Entry` as a system entry."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger.base.types.entry import Entry
from src.ledger.extension.posting import submit_system_journal_entry
from src.ledger.orm.journal import JournalEntry
from src.platform import require_base_currency


async def post_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_date: date,
    memo: str,
    entry: Entry,
    base_currency: str | None = None,
    source_id: UUID | None = None,
) -> JournalEntry:
    """Persist a balanced :class:`Entry` as a posted system entry."""
    base_currency = require_base_currency(base_currency)
    lines_data = [
        {
            "account_id": leg.account_id,
            "direction": leg.direction,
            "amount": leg.money.amount,
            "currency": leg.money.currency.code,
            "fx_rate": leg.fx_rate,
            "event_type": leg.event_type,
            "tags": leg.tags,
        }
        for leg in entry.legs
    ]
    posted = await submit_system_journal_entry(
        db,
        user_id=user_id,
        entry_date=entry_date,
        memo=memo,
        lines_data=lines_data,
        base_currency=base_currency,
        source_id=source_id,
    )
    await db.refresh(posted, ["lines"])
    return posted
