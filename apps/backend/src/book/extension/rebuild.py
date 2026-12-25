"""All steps for one user: read the rows, say which are one event, say what each was, and make the entries follow."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.book.base.categories import CATEGORIES, Category
from src.book.base.postings import Book, Entry, Line, Side, booked_by_hand
from src.book.base.resolution import LATEST, Event, events_of, judge, pair_transfers
from src.book.extension.accounts import settle_accounts
from src.book.orm.tables import Judgement, Resolution
from src.extraction import read_statement_rows
from src.identity import get_effective_base_currency
from src.ledger import (
    AccountNature,
    AccountType,
    DerivedEntry,
    DerivedLine,
    Direction,
    account_service,
    fit_journal_memo,
    get_or_create_processing_account,
    lines_by_hand,
    replace_derived_entries,
)
from src.platform import ServiceUnavailableError
from src.pricing import get_exchange_rate_series

_OTHER_SIDES: dict[Side, tuple[str, AccountType, AccountNature]] = {
    Side.OUTSIDE: ("Own Accounts Outside These Books", AccountType.EQUITY, AccountNature.OWNER_EQUITY),
    Side.CARD_BILL: ("Expense - Card Bills", AccountType.EXPENSE, AccountNature.OPERATING_EXPENSE),
    Side.CONFIRM_INCOME: ("Income - To Confirm", AccountType.INCOME, AccountNature.OPERATING_INCOME),
    Side.CONFIRM_EXPENSE: ("Expense - To Confirm", AccountType.EXPENSE, AccountNature.OPERATING_EXPENSE),
    # One line for both directions: below zero where the file shows more money than its rows.
    Side.ON_STATEMENT: ("Unexplained on statements", AccountType.EXPENSE, AccountNature.OPERATING_EXPENSE),
}


# What the reports call these entries: a balance, and not money that moved.
_BALANCES = {
    Side.OPENING: "opening_balance",
    Side.UNEXPLAINED: account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
}


def _event_type(entry: Entry) -> str | None:
    """What the reports call the lines of an entry that is not income or spending."""
    sides = {line.account for line in entry.lines}
    if Side.IN_TRANSIT in sides:
        return "transfer_in" if entry.lines[0].direction is Direction.DEBIT else "transfer_out"
    return next((name for side, name in _BALANCES.items() if side in sides), None)


def _days(events: list[Event]) -> dict[str, set[date]]:
    """The days on which each currency needs a rate: its own, and those of an exchange that it may be a side of."""
    moved: dict[str, set[date]] = defaultdict(set)
    for event in events:
        moved[event.first.currency].add(event.first.on)
    every = set[date]().union(*moved.values())
    near = {
        currency: {on + timedelta(days=n) for on in own for n in range(-LATEST, LATEST + 1)}
        for currency, own in moved.items()
    }
    return defaultdict(set, {currency: every & near[currency] for currency in moved})


async def _rates(db: AsyncSession, base: str, days: dict[str, set[date]]) -> dict[tuple[str, date], Decimal]:
    """The rate of each day. A day without one takes the nearest."""
    rates = {(base, day): Decimal("1") for day in days.get(base, ())}
    for currency in days.keys() - {base}:
        found = await get_exchange_rate_series(db, currency, base, sorted(days[currency]), lazy_load=True)
        if not found:
            raise ServiceUnavailableError(
                f"No exchange rate from {currency} to {base} is known yet. Nothing was changed."
            )
        for day in days[currency]:
            nearest = min(found, key=lambda known, day=day: abs((known - day).days))
            rates[(currency, day)] = found[nearest].quantize(Decimal("0.000001"))
    return rates


async def _account(db: AsyncSession, user_id: UUID, base: str, of: Side | Category, currency: str) -> UUID:
    """The account of a category or of another side, made when it is first needed."""
    match of:
        case Side.IN_TRANSIT:
            account = await get_or_create_processing_account(db, user_id, currency=base)
        case Side.OPENING:
            account = await account_service.get_or_create_opening_balance_equity_account(db, user_id, currency)
        case Side.UNEXPLAINED:
            account = await account_service.get_or_create_unexplained_gap_equity_account(db, user_id, currency)
        case Side.FX_GAIN | Side.FX_LOSS:
            account = await account_service.get_or_create_fx_gain_loss_account(
                db, user_id=user_id, base_currency=base, is_gain=of is Side.FX_GAIN
            )
        case _:
            if isinstance(of, Side):
                name, kind, nature = _OTHER_SIDES[of]
            else:
                category = CATEGORIES[of]
                name, kind, nature = category.account.format(currency=currency), category.type, category.nature
            account = await account_service.get_or_create_default_account(
                db, user_id=user_id, account_type=kind, currency=currency, name=name, nature=nature
            )
    return account.id


async def _derived(
    db: AsyncSession, user_id: UUID, base: str, entries: list[Entry], securities: dict[UUID, UUID]
) -> list[DerivedEntry]:
    accounts: dict[tuple[Side | Category, str], UUID] = {}

    async def line(of: Line, source: UUID, event_type: str | None, gap: tuple[str, str] | None) -> DerivedLine:
        if of.account is Category.INVESTMENT_TRADE and source in securities:
            of = replace(of, account=securities[source])
            category = Category.INVESTMENT_TRADE.value
            return DerivedLine(of.account, of.direction, of.amount, of.currency, of.rate, category, event_type, gap)
        if isinstance(of.account, UUID):
            return DerivedLine(of.account, of.direction, of.amount, of.currency, of.rate, None, event_type, gap)
        key = (of.account, of.currency)
        if key not in accounts:
            accounts[key] = await _account(db, user_id, base, *key)
        category = of.account.value if isinstance(of.account, Category) else None
        return DerivedLine(accounts[key], of.direction, of.amount, of.currency, of.rate, category, event_type, gap)

    derived = []
    for entry in entries:
        gap = None if entry.gap is None else (entry.gap[0].isoformat(), entry.gap[1].isoformat())
        lines = tuple([await line(of, entry.source, _event_type(entry), gap) for of in entry.lines])
        derived.append(DerivedEntry(entry.id, entry.on, fit_journal_memo(entry.memo), lines, entry.source))
    return derived


async def _judgements(db: AsyncSession, user_id: UUID) -> tuple[dict[tuple[str, bool], Category], dict[UUID, Category]]:
    """What each payer is, and what a person said of single events."""
    payers, events = {}, {}
    for subject, category in await db.execute(
        select(Judgement.subject, Judgement.category).where(Judgement.user_id == user_id)
    ):
        kind, _, name = subject.partition(" ")
        if kind == "event":
            events[UUID(name)] = Category(category)
        else:
            payers[(name, kind == "in")] = Category(category)
    return payers, events


async def lock_book(db: AsyncSession, user_id: UUID) -> None:
    """One change of the books of a user at a time, until the commit."""
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"book:{user_id}", 0))))


async def rebuild(db: AsyncSession, user_id: UUID, securities: Mapping[str, UUID]) -> None:
    """Make the entries of the user follow from the rows of the approved statements. The caller commits.

    ``securities`` is the account that holds the securities of each broker: a trade of the broker moves it.
    """
    await lock_book(db, user_id)
    await db.flush()
    await settle_accounts(db, user_id)
    rows, printed = await read_statement_rows(db, user_id)
    events = events_of(rows)
    hand = await lines_by_hand(db, user_id, {of.account_id for of in (*rows, *printed)})
    base = await get_effective_base_currency(db, user_id=user_id)
    days = _days(events)
    for balance in printed:
        days[balance.currency] |= {balance.start, balance.end}
    rates = await _rates(db, base, days)
    book = Book(base, lambda currency, on: rates[(currency, on)])

    judge(events, *await _judgements(db, user_id))
    typed = booked_by_hand(events, hand, printed)
    pair_transfers([event for event in events if event.id not in typed], book.value)

    await db.execute(delete(Resolution).where(Resolution.user_id == user_id))
    if events:
        await db.execute(
            insert(Resolution),
            [
                {
                    "row_id": row.id,
                    "user_id": user_id,
                    "event_id": event.id,
                    "other_event_id": event.other.id if event.other else None,
                }
                for event in events
                for row in event.rows
            ],
        )
    of_rows = {row.id: securities[row.broker] for row in rows if row.broker in securities}
    entries = await _derived(db, user_id, base, book.entries(events, printed, hand, typed), of_rows)
    await replace_derived_entries(db, user_id, base, entries)
