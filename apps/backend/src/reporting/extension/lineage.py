"""Account lineage report."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import EntrySource, read_entry_sources
from src.ledger import get_owned_account_or_none, list_account_lineage_lines
from src.observability import get_logger
from src.pricing import FxWarning
from src.reporting.extension._core import _get_fx_rates_map
from src.reporting.extension.reporting_calc import (
    ReportError,
    _normalize_currency,
    _quantize_money,
    _signed_amount,
)

logger = get_logger(__name__)


def _source(source: EntrySource | None) -> dict[str, Any] | None:
    if source is None:
        return None
    return {
        "statement_id": source.statement_id,
        "filename": source.filename,
        "date": source.on,
        "direction": None if source.money_in is None else "IN" if source.money_in else "OUT",
        "amount": source.amount,
        "currency": source.currency,
        "text": source.text,
    }


async def get_account_lineage(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID,
    *,
    as_of_date: date,
    start_date: date | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """Return the posted/reconciled journal lines behind one account's balance, each with its row and file.

    Mirrors the balance-sheet aggregation filters (status, as_of_date, optional
    start_date) but keeps lines disaggregated so each contributing line exposes
    what it is from. Amounts are signed using the same accounting rules and converted
    into the report currency.
    """
    account = await get_owned_account_or_none(db, user_id=user_id, account_id=account_id)
    if account is None:
        raise ReportError(f"Account {account_id} not found", status_code=404)

    target_currency = _normalize_currency(currency or account.currency)

    rows = await list_account_lineage_lines(
        db,
        user_id,
        account_id,
        as_of_date=as_of_date,
        start_date=start_date,
    )
    currencies = {line.currency.upper() for line, _entry in rows}
    fx_warnings: list[FxWarning] = []
    fx_rates = (
        await _get_fx_rates_map(db, currencies, target_currency, as_of_date, fx_warnings=fx_warnings)
        if currencies
        else {}
    )

    booked = [entry.source_id for _line, entry in rows if entry.source_type == JournalEntrySourceType.BOOK]
    sources = await read_entry_sources(db, user_id, {source for source in booked if source}) if booked else {}

    lines: list[dict[str, Any]] = []
    total = Decimal("0")
    for line, entry in rows:
        rate = fx_rates.get(line.currency.upper())
        signed = (
            _quantize_money(_signed_amount(account.type, line.direction, line.amount) * rate)
            if rate is not None
            else Decimal("0.00")
        )
        total += signed
        lines.append(
            {
                "journal_line_id": line.id,
                "journal_entry_id": entry.id,
                "entry_date": entry.entry_date,
                "memo": entry.memo,
                "direction": line.direction,
                "original_amount": line.amount,
                "original_currency": line.currency,
                "amount": signed,
                "source": _source(sources.get(entry.source_id)) if entry.source_id else None,
            }
        )

    return {
        "account_id": account.id,
        "account_name": account.name,
        "account_type": account.type,
        "currency": target_currency,
        "as_of_date": as_of_date,
        "start_date": start_date,
        "total": _quantize_money(total),
        "lines": lines,
        "fx_warnings": fx_warnings,
    }
