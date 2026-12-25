"""The entries of a book: one for each event, and one for each balance that the statements print and the rows do not
explain. The same rows give the same entries with the same ids.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid5

from src.audit.money import to_money
from src.book.base.categories import CATEGORIES, OWN_MOVE, Category
from src.book.base.resolution import EARLIEST, LATEST, NAMESPACE, Event
from src.extraction import PrintedBalance
from src.ledger import Direction, HandLine

# A transfer can wait so long for its other side: the next monthly statement of another account shows it.
WAITS = timedelta(days=45)


class Side(StrEnum):
    """The other side of an entry where it is not a category."""

    IN_TRANSIT = "in transit"
    OPENING = "opening balance"
    UNEXPLAINED = "unexplained"
    # An own account that has no statements here.
    OUTSIDE = "outside"
    CARD_BILL = "card bill"
    CONFIRM_INCOME = "income to confirm"
    CONFIRM_EXPENSE = "expense to confirm"
    FX_GAIN = "fx gain"
    FX_LOSS = "fx loss"


@dataclass(frozen=True, slots=True)
class Line:
    # An own account, or what the account is of.
    account: UUID | Side | Category
    direction: Direction
    amount: Decimal
    currency: str
    rate: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Entry:
    id: UUID
    on: date
    memo: str
    lines: tuple[Line, ...]
    # The row that it is of, or the statement that prints the balance.
    source: UUID
    # The days that no file covers, where money that no row explains moved in them.
    gap: tuple[date, date] | None = None


Rates = Callable[[str, date], Decimal]


def signed(event: Event) -> Decimal:
    return event.first.amount if event.first.money_in else -event.first.amount


class Book:
    def __init__(self, base: str, rates: Rates) -> None:
        self.base, self.rates = base, rates

    def value(self, event: Event) -> Decimal:
        return to_money(event.first.amount * self.rates(event.first.currency, event.first.on))

    def _line(self, account: UUID | Side | Category, money_in: bool, amount: Decimal, currency: str, on: date) -> Line:
        rate = None if currency == self.base else self.rates(currency, on)
        return Line(account, Direction.DEBIT if money_in else Direction.CREDIT, amount, currency, rate)

    def _other_side(self, event: Event, read_until: Mapping[UUID, date]) -> UUID | Side | Category:
        row = event.first
        if event.category in OWN_MOVE:
            shows_by = row.on + timedelta(days=-EARLIEST if row.money_in else LATEST)
            if row.on > max(read_until.values()) - WAITS and any(
                last < shows_by for account, last in read_until.items() if account != row.account_id
            ):
                return Side.IN_TRANSIT
            # The card is not in the books, so its bill is all that is known of what was bought with it.
            return Side.CARD_BILL if event.category is Category.CARD_REPAYMENT and not row.money_in else Side.OUTSIDE
        if CATEGORIES[event.category].type is None:
            return Side.CONFIRM_INCOME if row.money_in else Side.CONFIRM_EXPENSE
        return event.category

    def _entry(self, event: Event, read_until: Mapping[UUID, date]) -> Entry:
        row, other = event.first, event.other
        if other is None:
            side = self._other_side(event, read_until)
            on = row.on
            if side is Side.IN_TRANSIT:
                value = self.value(event)
                back = self._line(side, not row.money_in, value, self.base, on)
            else:
                back = self._line(side, not row.money_in, row.amount, row.currency, on)
            lines = (self._line(row.account_id, row.money_in, row.amount, row.currency, on), back)
            return Entry(event.id, row.on, row.text, lines, row.id)
        # Both sides go through the money in transit, at the rate of the day that the money left.
        out = other if row.money_in else event
        left = self.value(out)
        own = self._line(row.account_id, row.money_in, row.amount, row.currency, out.first.on)
        transit = self._line(Side.IN_TRANSIT, not row.money_in, left, self.base, out.first.on)
        lines = [own, transit]
        if event is not out and row.currency != out.first.currency:
            difference = to_money(row.amount * (own.rate or 1)) - left
            if difference:
                side = Side.FX_GAIN if difference > 0 else Side.FX_LOSS
                lines.append(self._line(side, difference < 0, abs(difference), self.base, row.on))
        return Entry(event.id, row.on, row.text, tuple(lines), row.id)

    def _balances(
        self, printed: Sequence[PrintedBalance], events: Sequence[Event], hand: Sequence[HandLine]
    ) -> Iterable[Entry]:
        """The first balance of an own account, and each later one that its rows do not reach."""
        first = min(printed, key=lambda balance: (balance.start, balance.end))
        account, currency = first.account_id, first.currency
        before = sum((line.amount for line in hand if line.on < first.start), Decimal("0"))
        checks = [
            (uuid5(NAMESPACE, f"{account} opening"), Side.OPENING, first.start, first.opening - before, first, None)
        ]
        added, seen, until = first.opening - before, set[UUID](), first.end
        for balance in sorted(printed, key=lambda balance: (balance.end, balance.start)):
            seen.add(balance.statement_id)
            reached = (
                added
                # Not a row that only a later statement lists: on the last day, or a purchase that the card posts late.
                + sum(
                    signed(event)
                    for event in events
                    if event.first.on < balance.start or any(row.statement_id in seen for row in event.rows)
                )
                + sum((line.amount for line in hand if line.on <= balance.end), Decimal("0"))
            )
            missing = to_money(balance.closing - reached)
            if missing:
                own = sum(
                    signed(event)
                    for event in events
                    if any(row.statement_id == balance.statement_id for row in event.rows)
                )
                # Its own rows lead from its first balance to its last: what is missing happened before it.
                on = balance.start if to_money(balance.opening + own - balance.closing) == 0 else balance.end
                entry_id = uuid5(NAMESPACE, f"{account} {balance.start} {balance.end}")
                gap = (until, on) if on == balance.start and until < on else None
                checks.append((entry_id, Side.UNEXPLAINED, on, missing, balance, gap))
                added += missing
            until = max(until, balance.end)
        for entry_id, side, on, amount, of, gap in checks:
            if amount := to_money(amount):
                yield Entry(
                    entry_id,
                    on,
                    "Opening balance" if side is Side.OPENING else "Balance that no statement row explains",
                    (
                        self._line(account, amount > 0, abs(amount), currency, on),
                        self._line(side, amount < 0, abs(amount), currency, on),
                    ),
                    of.statement_id,
                    gap,
                )

    def entries(
        self, events: Sequence[Event], printed: Sequence[PrintedBalance], hand: Sequence[HandLine]
    ) -> list[Entry]:
        by_account: Mapping[UUID, list[Event]] = defaultdict(list)
        by_hand: Mapping[UUID, list[HandLine]] = defaultdict(list)
        balances: Mapping[UUID, list[PrintedBalance]] = defaultdict(list)
        for event in events:
            by_account[event.first.account_id].append(event)
        for line in hand:
            by_hand[line.account_id].append(line)
        for balance in printed:
            balances[balance.account_id].append(balance)
        read_until = {account: max(balance.end for balance in own) for account, own in balances.items()}
        entries = [self._entry(event, read_until) for event in events]
        for account, own in balances.items():
            entries += self._balances(own, by_account[account], by_hand[account])
        return entries


def without_hand_entries(events: Iterable[Event], hand: Iterable[HandLine], near_days: int = 3) -> list[Event]:
    """An event that a person already booked by hand is not booked again."""
    free = list(hand)
    left = []
    for event in sorted(events, key=lambda event: (event.first.on, str(event.id))):
        row = event.first
        booked = min(
            (
                line
                for line in free
                if line.account_id == row.account_id
                and line.amount == signed(event)
                and abs((line.on - row.on).days) <= near_days
            ),
            key=lambda line: abs((line.on - row.on).days),
            default=None,
        )
        if booked is None:
            left.append(event)
        else:
            free.remove(booked)
    return left
