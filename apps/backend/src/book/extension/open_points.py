"""What is open in the books, as one list.

The home page, the bell, Audit, the chat and the report package read it, and nothing else counts or lists open
things. A point never stops a report: what no row says is booked and marked to confirm.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.book.base.categories import PLACING_CATEGORIES
from src.book.base.open_points import OpenPoint
from src.book.base.postings import gap_months
from src.book.extension.words import read_payers
from src.extraction import active_run_kinds, list_atomic_positions_for_user, list_open_files
from src.ledger import (
    AccountType,
    Direction,
    account_service,
    list_active_ledger_lines_with_accounts,
    list_unclassified_accounts_that_move_money,
)
from src.portfolio import portfolio_market_basis_by_account


async def list_open_points(db: AsyncSession, user_id: UUID, until: date, base: str) -> list[OpenPoint]:
    """Everything that is open up to ``until``: files and the days that no file covers, then payers with the most
    money first, then accounts of which nobody knows what they are, then holdings without a price or a type."""
    return [
        *await _files(db, user_id, until),
        *await _balances(db, user_id, until),
        *await _payers(db, user_id, until, base),
        *await _accounts(db, user_id, until),
        *await _holdings(db, user_id, until, base),
    ]


async def _files(db: AsyncSession, user_id: UUID, until: date) -> list[OpenPoint]:
    files = await list_open_files(db, user_id, until)
    # Nothing is asked about a file that is still being read or booked.
    busy = await active_run_kinds(db, [of.statement_id for of in files])
    return [
        OpenPoint(
            kind="file", says=of.says, href=f"/statements/{of.statement_id}", amount=of.amount, currency=of.currency
        )
        for of in files
        if of.statement_id not in busy
    ]


async def _balances(db: AsyncSession, user_id: UUID, until: date) -> list[OpenPoint]:
    """Where a printed balance is not reached: the months that have no file, else what the difference is."""
    months: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    moved: defaultdict[tuple[str, str], Decimal] = defaultdict(Decimal)
    differs: defaultdict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for line, account in await list_active_ledger_lines_with_accounts(
        db, user_id, account_types=(AccountType.ASSET, AccountType.LIABILITY), as_of_date=until
    ):
        if line.event_type != account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE:
            continue
        key = (account.name, line.currency)
        amount = line.amount if line.direction is Direction.DEBIT else -line.amount
        tags = line.tags or {}
        if missing := gap_months(tags.get("gap_start"), tags.get("gap_end")):
            months[key].update(missing)
            moved[key] += amount
        else:
            differs[key] += amount

    missing_files = [
        OpenPoint(
            kind="file",
            says=f"{name}: no file covers {', '.join(sorted(found))}.",
            href=f"/upload?month={min(found)}",
            amount=abs(moved[name, currency]),
            currency=currency,
        )
        for (name, currency), found in sorted(months.items())
    ]
    return missing_files + [
        OpenPoint(
            kind="file",
            says=f"{name}: the printed balance and the rows with your own entries differ by "
            f"{currency} {abs(amount):,.2f}.",
            href="/journal",
            amount=abs(amount),
            currency=currency,
        )
        for (name, currency), amount in sorted(differs.items())
        if amount
    ]


async def _payers(db: AsyncSession, user_id: UUID, until: date, base: str) -> list[OpenPoint]:
    return [
        OpenPoint(
            kind="payer",
            says=f"{of.text}: {of.currency} {of.amount:,.2f} {'received' if of.money_in else 'paid'}, "
            "and no file says what for.",
            href="/audit?tab=needs-you#payers",
            amount=of.amount,
            currency=of.currency,
        )
        for of in await read_payers(db, user_id, base, to_confirm=True, until=until)
    ]


async def _accounts(db: AsyncSession, user_id: UUID, until: date) -> list[OpenPoint]:
    accounts = await list_unclassified_accounts_that_move_money(
        db, user_id, start_date=date.min, end_date=until, as_of_date=until, placing_categories=PLACING_CATEGORIES
    )
    return [
        OpenPoint(kind="account", says=f"Say what kind of account {of.name} is.", href="/settings?tab=accounts")
        for of in accounts
    ]


async def _holdings(db: AsyncSession, user_id: UUID, until: date, base: str) -> list[OpenPoint]:
    """Holdings that have no price up to the day, then those whose newest list states no asset type."""
    warnings: list[dict[str, str]] = []
    await portfolio_market_basis_by_account(db, user_id, as_of_date=until, target_currency=base, warnings=warnings)
    without_price = sorted(
        {of["asset_identifier"] for of in warnings if of["type"] == "missing_portfolio_price_as_of_date"}
    )
    newest: dict[str, str | None] = {}
    for position in await list_atomic_positions_for_user(db, user_id, as_of_date=until):
        key = position.asset_identifier.strip().upper()
        newest.setdefault(key, None if position.asset_type else position.asset_identifier)
    without_type = sorted(identifier for identifier in newest.values() if identifier is not None)
    return [
        OpenPoint(
            kind="holding",
            says=f"{identifier} has no price, so it is not in the totals.",
            href="/portfolio?panel=prices",
        )
        for identifier in without_price
    ] + [
        OpenPoint(kind="holding", says=f"No file says what kind of asset {identifier} is.", href="/upload")
        for identifier in without_type
    ]
