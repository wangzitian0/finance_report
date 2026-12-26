"""What the book says of each row, and what a person says back."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.book.base.categories import Category
from src.book.base.resolution import Word, payer_of, speaks
from src.book.extension.payers import subject
from src.book.orm.tables import Judgement, Resolution
from src.extraction import StatementRow, list_source_rows
from src.identity import get_effective_base_currency
from src.pricing import get_exchange_rate_series


@dataclass(frozen=True, slots=True)
class BookRow:
    """One row of a file, with what the book knows of it."""

    row: StatementRow
    # Rows of two files with one event ID are one movement of money. None while the statement is not in the books.
    event_id: UUID | None
    # The other side, when this is a transfer between two own accounts.
    other: StatementRow | None
    payer: str
    category: Category
    reason: str
    by_person: bool
    # The word of the person is on this movement only, and not on its payer.
    single: bool

    @property
    def to_confirm(self) -> bool:
        return self.category is Category.TO_CONFIRM and self.other is None


@dataclass(frozen=True, slots=True)
class PayerTotal:
    """All movements of one payer in one direction and currency."""

    payer: str
    text: str
    money_in: bool
    currency: str
    amount: Decimal
    times: int
    last: date
    category: Category
    reason: str
    by_person: bool


async def read_book_rows(db: AsyncSession, user_id: UUID) -> list[BookRow]:
    """Every row of every file. Reads the records and works nothing out."""
    rows = await list_source_rows(db, user_id)
    found = await db.execute(
        select(Resolution.row_id, Resolution.event_id, Resolution.other_event_id).where(Resolution.user_id == user_id)
    )
    events = {row_id: (event_id, other) for row_id, event_id, other in found}
    alike: dict[UUID, list[StatementRow]] = defaultdict(list)
    for row in rows:
        if row.id in events:
            alike[events[row.id][0]].append(row)
    said = {
        of.subject: Word(Category(of.category), of.by_person, of.reason)
        for of in await db.scalars(select(Judgement).where(Judgement.user_id == user_id))
    }
    payers = {(name, kind == "in"): word for kind, _, name, word in ((*of.partition(" "), w) for of, w in said.items())}
    named = {event_id: speaks(each, payers) for event_id, each in alike.items()}

    def of(row: StatementRow) -> BookRow:
        event_id, other = events.get(row.id, (None, None))
        names, word = named[event_id] if event_id else speaks([row], payers)
        name = subject((payer_of(names), row.money_in))
        own = said.get(f"event {event_id}")
        word = own or word
        return BookRow(
            row,
            event_id,
            alike[other][0] if other in alike else None,
            name,
            word.category if word else Category.TO_CONFIRM,
            word.reason if word else "",
            word.by_person if word else False,
            own is not None,
        )

    return [of(row) for row in rows]


@dataclass(frozen=True, slots=True)
class BookStats:
    movements: int
    to_confirm: int


async def read_stats(db: AsyncSession, user_id: UUID) -> BookStats:
    """The movements in the books, and how many of them nobody knows the purpose of."""
    waits = {of.event_id: of.to_confirm for of in await read_book_rows(db, user_id) if of.event_id is not None}
    return BookStats(len(waits), sum(waits.values()))


async def read_payers(
    db: AsyncSession, user_id: UUID, base: str, *, to_confirm: bool = False, until: date | None = None
) -> list[PayerTotal]:
    """The payers of what is in the books, most money first. A movement that two files list counts once."""
    seen: set[UUID] = set()
    groups: dict[tuple[str, str, Category], list[BookRow]] = defaultdict(list)
    for of in await read_book_rows(db, user_id):
        if of.event_id is None or of.event_id in seen or (to_confirm and not of.to_confirm):
            continue
        if until is not None and of.row.on > until:
            continue
        seen.add(of.event_id)
        groups[(of.payer, of.row.currency, of.category)].append(of)
    totals = [
        PayerTotal(
            name,
            rows[-1].row.party or rows[-1].row.memo or rows[-1].row.text,
            rows[-1].row.money_in,
            currency,
            sum((of.row.amount for of in rows), Decimal(0)),
            len(rows),
            rows[-1].row.on,
            category,
            rows[-1].reason,
            rows[-1].by_person,
        )
        for (name, currency, category), rows in groups.items()
    ]
    worth = await _worth(db, base, [(total.currency, total.last) for total in totals])
    return sorted(totals, key=lambda total: (-total.amount * worth[total.currency], total.payer))


async def _worth(db: AsyncSession, base: str, days: list[tuple[str, date]]) -> dict[str, Decimal]:
    """A rate of each currency, to say which money is more. Only an order depends on it."""
    worth = {base: Decimal(1)}
    for currency in {currency for currency, _ in days} - {base}:
        day = max(on for of, on in days if of == currency)
        # A currency without a rate counts as it stands.
        worth[currency] = (await get_exchange_rate_series(db, currency, base, [day])).get(day, Decimal(1))
    return worth


async def files_to_look_at(db: AsyncSession, user_id: UUID) -> list[UUID]:
    """The files with money in the books that nobody knows the purpose of, the largest movement first."""
    waiting = [of.row for of in await read_book_rows(db, user_id) if of.event_id is not None and of.to_confirm]
    base = await get_effective_base_currency(db, user_id=user_id)
    worth = await _worth(db, base, [(row.currency, row.on) for row in waiting])
    waiting.sort(key=lambda row: (-row.amount * worth[row.currency], str(row.id)))
    return list(dict.fromkeys(row.statement_id for row in waiting))


async def say(db: AsyncSession, user_id: UUID, of: str, category: Category | None) -> bool:
    """Keep the word of a person on a payer or on one event ("event <id>"). None takes it back.

    False when the user has no such payer and no such event.
    """
    if not any(of in (row.payer, f"event {row.event_id}") for row in await read_book_rows(db, user_id)):
        return False
    if category is None:
        await db.execute(delete(Judgement).where(Judgement.user_id == user_id, Judgement.subject == of))
        return True
    word = {"category": category.value, "reason": "", "by_person": True}
    await db.execute(
        insert(Judgement)
        .values(id=uuid4(), user_id=user_id, subject=of, **word)
        .on_conflict_do_update(index_elements=["user_id", "subject"], set_=word)
    )
    return True
