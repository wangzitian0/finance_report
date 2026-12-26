"""Which rows are one event, and which two events are one transfer. All rows of all accounts are read together.

Nothing here changes a row. The answer is a function of the rows and of what each payer is, so one more statement,
or one statement less, gives the same answer in any order of upload.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid5

from src.book.base.categories import OWN_MOVE, Category
from src.extraction import StatementRow

NAMESPACE = UUID("6f1d3c1e-8a51-4b53-9f0f-1f2f7c5a7d11")
# A card shows a payment on the day it was made and the bank after the weekend, so money can arrive before it left.
EARLIEST, LATEST = -3, 7
# Two amounts in two currencies are one exchange when their values differ by no more than the spread of a bank.
SPREAD = Decimal("0.03")


@dataclass(slots=True)
class Event:
    """One movement of money on one own account. Two statements that both list it have a row of it each."""

    id: UUID
    rows: list[StatementRow]
    category: Category = Category.TO_CONFIRM
    # A person said what this one is.
    stated: bool = False
    # The same money on another own account.
    other: Event | None = field(default=None, repr=False)

    @property
    def first(self) -> StatementRow:
        return self.rows[0]


def payer(text: str) -> str:
    """Who is on the other side, as far as the text says it: the text without dates, references and numbers."""
    words = re.sub(r"[#*/:_-]", " ", re.sub(r"\(.*?\)", " ", text.upper())).split()
    return " ".join(word for word in words if not re.search(r"\d{3,}", word)) or "?"


@dataclass(frozen=True, slots=True)
class Word:
    """What somebody said a payer or an event is."""

    category: Category
    by_person: bool = False
    reason: str = ""


def payer_of(row: StatementRow) -> str:
    """Who is on the other side: whom a picture of the file names for the row, else as far as the text says it."""
    return payer(row.party or row.memo or row.text)


def word_on(row: StatementRow, payers: Mapping[tuple[str, bool], Word]) -> Word | None:
    """What the payer of a row is, when its text and a picture of it may name two.

    A person's word wins, on the pictured payer first. Else the picture, which says more than the printed line. A picture
    that the model could not judge takes no category away.
    """
    printed = payers.get((payer(row.text), row.money_in))
    pictured = payers.get((payer_of(row), row.money_in)) if row.picture else None
    ranked = (
        pictured if pictured and pictured.by_person else None,
        printed if printed and printed.by_person else None,
        pictured if pictured and pictured.category is not Category.TO_CONFIRM else None,
        printed,
        pictured,
    )
    return next((word for word in ranked if word), None)


def speaks(rows: Iterable[StatementRow], payers: Mapping[tuple[str, bool], Word]) -> tuple[StatementRow, Word | None]:
    """The row that names the payer of a movement, and what that payer is.

    Files word one movement differently. A wording that a person judged counts for all of them, then one that the model
    could judge.
    """

    def rank(each: tuple[StatementRow, Word | None]) -> tuple:
        row, word = each
        known = word is not None and word.category is not Category.TO_CONFIRM
        return not (word and word.by_person), not known, not row.picture, payer(row.text)

    return min(((row, word_on(row, payers)) for row in rows), key=rank)


def events_of(rows: Iterable[StatementRow]) -> list[Event]:
    """Rows of two statements that say the same of one account and day are one event. Two in one statement are two."""
    alike: dict[tuple, dict[UUID, list[StatementRow]]] = defaultdict(lambda: defaultdict(list))
    for row in sorted(rows, key=lambda row: (row.on, str(row.statement_id), row.position)):
        alike[(row.account_id, row.currency, row.on, row.money_in, row.amount)][row.statement_id].append(row)
    events: list[Event] = []
    for key, by_statement in alike.items():
        found: list[list[StatementRow]] = []
        for listed in by_statement.values():
            free, late = list(found), []
            for row in listed:
                same = next((group for group in free if payer(group[0].text) == payer(row.text)), None)
                if same is None:
                    late.append(row)
                else:
                    same.append(row)
                    free = [group for group in free if group is not same]
            for row in late:
                if free:
                    free.pop(0).append(row)
                else:
                    found.append([row])
        seen: Counter[str] = Counter()
        for group in found:
            name = min(payer(row.text) for row in group)
            events.append(Event(uuid5(NAMESPACE, repr((*map(str, key), name, seen[name]))), group))
            seen[name] += 1
    return events


def judge(events: Iterable[Event], payers: Mapping[tuple[str, bool], Word], said: Mapping[UUID, Category]) -> None:
    """What a person said of one event, else what the payer is."""
    for event in events:
        event.stated = event.id in said
        _, word = speaks(event.rows, payers)
        event.category = said.get(event.id) or (word.category if word else Category.TO_CONFIRM)


def _likeness(event: Event) -> int:
    """How much the event itself speaks for a transfer: it says so, it says nothing, or it names someone else."""
    if event.category in OWN_MOVE:
        return 2
    if event.category in (Category.TO_CONFIRM, Category.LOAN_PRINCIPAL, Category.INVESTMENT_TRADE):
        return -9 if event.stated else 1
    return -9 if event.stated else 0


def pair_transfers(events: Sequence[Event], value: Callable[[Event], Decimal]) -> None:
    """Join what left one own account with what reached another. The closest in time first.

    One of the two sides says that it is a transfer, or neither says anything else. ``value`` is the amount in the
    base currency: an exchange joins two amounts of about one value, and one of its sides has to say it.
    """
    sent = [event for event in events if not event.first.money_in]
    received: dict[object, list[Event]] = defaultdict(list)
    for event in events:
        if event.first.money_in:
            received[(event.first.currency, event.first.amount)].append(event)
            received[event.first.on].append(event)

    def join(candidates: Iterable[tuple[Event, Event]], needed: int) -> None:
        near = []
        for out, back in candidates:
            days = (back.first.on - out.first.on).days
            likeness = _likeness(out) + _likeness(back)
            if likeness >= needed and out.first.account_id != back.first.account_id and EARLIEST <= days <= LATEST:
                near.append(((-likeness, abs(days), days < 0, out.first.on, str(out.id), str(back.id)), out, back))
        for _, out, back in sorted(near, key=lambda each: each[0]):
            if out.other is None and back.other is None:
                out.other, back.other = back, out

    join(
        ((out, back) for out in sent for back in received[(out.first.currency, out.first.amount)]),
        needed=2,
    )
    says_so = [event for event in sent if event.other is None and _likeness(event) > 0]
    join(
        (
            (out, back)
            for out in says_so
            for days in range(EARLIEST, LATEST + 1)
            for back in received[out.first.on + timedelta(days=days)]
            if back.other is None
            and back.first.currency != out.first.currency
            and abs(value(out) - value(back)) <= SPREAD * max(value(out), value(back))
        ),
        needed=3,
    )
