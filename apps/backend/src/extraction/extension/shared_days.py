"""Read the statements of an account as ``base/shared_days`` compares them."""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.audit.money.currency import normalize_currency_code
from src.extraction.base.shared_days import (
    ListedRow,
    Listing,
    RowsOfEqualEvents,
    last_listing,
    rows_of_equal_events,
    shared_events,
)
from src.extraction.base.source_vocabulary import BankStatementStatus, TransactionDirection
from src.extraction.extension.statement_validation import resolve_statement_transactions
from src.extraction.orm.statement_summary import StatementSummary


async def _listings(db: AsyncSession, statement: StatementSummary) -> dict[str, Listing]:
    """What the statement shows in each of its currencies. A statement without all of its facts shows nothing."""
    start, end = statement.period_start, statement.period_end
    if start is None or end is None:
        return {}
    balances = {
        normalize_currency_code(bucket.currency.code): (bucket.opening.amount, bucket.closing.amount)
        for bucket in statement.typed_currency_balances()
    }
    opening = statement.effective_opening_balance()
    if statement.currency and opening is not None and statement.closing_balance is not None:
        balances[normalize_currency_code(statement.currency)] = (opening, statement.closing_balance)
    try:
        transactions = await resolve_statement_transactions(db, statement)
    except ValueError:
        return {}
    rows: dict[str, list[ListedRow]] = defaultdict(list)
    for row in transactions:
        amount = row.amount if row.direction == TransactionDirection.IN else -row.amount
        rows[normalize_currency_code(row.currency)].append(ListedRow(row.id, row.txn_date, amount))
    return {
        currency: Listing(statement.id, start, end, *balances[currency], tuple(rows[currency])) for currency in balances
    }


async def last_of_one_history(db: AsyncSession, first_id: UUID, second_id: UUID, currency: str) -> UUID | None:
    """Of two statements whose days overlap, the one that shows the account later on.

    ``None``: they disagree on a row or a balance that both should show.
    """
    listings = []
    for statement_id in (first_id, second_id):
        statement = await db.get(StatementSummary, statement_id)
        listings.append((await _listings(db, statement)).get(normalize_currency_code(currency)) if statement else None)
    one, other = listings
    last = last_listing(one, other) if one is not None and other is not None else None
    return last.statement_id if last is not None else None


async def _overlapping_listings(db: AsyncSession, user_id: UUID) -> list[list[Listing]]:
    """The approved statements whose days another one covers too, by account and currency."""
    other = aliased(StatementSummary)
    statements = await db.scalars(
        select(StatementSummary)
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.status == BankStatementStatus.APPROVED,
            exists().where(
                other.user_id == user_id,
                other.status == BankStatementStatus.APPROVED,
                other.account_id == StatementSummary.account_id,
                other.id != StatementSummary.id,
                other.period_start <= StatementSummary.period_end,
                other.period_end >= StatementSummary.period_start,
            ),
        )
        .order_by(StatementSummary.period_start, StatementSummary.id)
    )
    listings: dict[tuple[UUID | None, str], list[Listing]] = defaultdict(list)
    for statement in statements.all():
        for currency, listing in (await _listings(db, statement)).items():
            listings[statement.account_id, currency].append(listing)
    return list(listings.values())


async def rows_on_several_statements(db: AsyncSession, user_id: UUID) -> list[RowsOfEqualEvents]:
    """The rows that more than one approved statement of an account lists."""
    return [group for listings in await _overlapping_listings(db, user_id) for group in rows_of_equal_events(listings)]


async def statements_of_one_history(db: AsyncSession, user_id: UUID) -> set[frozenset[UUID]]:
    """The pairs of approved statements that agree on the days that both cover."""
    return {
        frozenset((one.statement_id, other.statement_id))
        for listings in await _overlapping_listings(db, user_id)
        for one, other in combinations(listings, 2)
        if shared_events(one, other) is not None
    }
