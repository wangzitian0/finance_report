"""The entries of a book: one for each event, and those for the balances that the statements print and the rows do not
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
#: The account of the money that went to, or came from, an own account that has no statements here.
OUTSIDE_ACCOUNT_NAME = "Own Accounts Outside These Books"


class Side(StrEnum):
    """The other side of an entry where it is not a category."""

    IN_TRANSIT = "in transit"
    OPENING = "opening balance"
    # What no file covers: money that moved between the last balance of one and the first of the next.
    UNEXPLAINED = "unexplained"
    # What the rows of a file leave open between the two balances that it prints.
    ON_STATEMENT = "unexplained on statements"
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

_MEMOS = {
    Side.OPENING: "Opening balance",
    Side.UNEXPLAINED: "Balance that no statement row explains",
    Side.ON_STATEMENT: "Unexplained on a statement",
}


def gap_months(gap_start: str | None, gap_end: str | None) -> list[str]:
    """The months that lie between the two days that the lines of an unexplained difference carry."""
    if not gap_start or not gap_end:
        return []
    try:
        start_d = date.fromisoformat(gap_start) + timedelta(days=1)
        end_d = date.fromisoformat(gap_end) - timedelta(days=1)
    except ValueError:
        return []
    if start_d > end_d:
        return []
    months: list[str] = []
    year, month = start_d.year, start_d.month
    while date(year, month, 1) <= end_d and len(months) < 120:
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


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
        self,
        printed: Sequence[PrintedBalance],
        events: Sequence[Event],
        hand: Sequence[HandLine],
        typed: Mapping[UUID, Decimal],
    ) -> Iterable[Entry]:
        """The first balance of an own account, and what the rows leave open of each later one."""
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
                    if event.id not in typed
                    and (event.first.on < balance.start or any(row.statement_id in seen for row in event.rows))
                )
                + sum((line.amount for line in hand if line.on <= balance.end), Decimal("0"))
            )
            missing = to_money(balance.closing - reached)
            if missing:
                # The file prints both balances, so what its own rows leave open is money that it did not show right.
                inside = _left_open(balance, printed, events, typed)
                of_the_days = f"{account} {balance.start} {balance.end}"
                if inside:
                    entry_id = uuid5(NAMESPACE, f"{of_the_days} rows")
                    checks.append((entry_id, Side.ON_STATEMENT, balance.end, inside, balance, None))
                if between := missing - inside:
                    gap = (until, balance.start) if until < balance.start else None
                    checks.append(
                        (uuid5(NAMESPACE, of_the_days), Side.UNEXPLAINED, balance.start, between, balance, gap)
                    )
                added += missing
            until = max(until, balance.end)
        for entry_id, side, on, amount, of, gap in checks:
            if amount := to_money(amount):
                yield Entry(
                    entry_id,
                    on,
                    _MEMOS[side],
                    (
                        self._line(account, amount > 0, abs(amount), currency, on),
                        self._line(side, amount < 0, abs(amount), currency, on),
                    ),
                    of.statement_id,
                    gap,
                )

    def entries(
        self,
        events: Sequence[Event],
        printed: Sequence[PrintedBalance],
        hand: Sequence[HandLine],
        typed: Mapping[UUID, Decimal],
    ) -> list[Entry]:
        """``typed`` names the events that a person booked by hand, with the amount that they typed."""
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
        entries = [self._entry(event, read_until) for event in events if event.id not in typed]
        for account, own in balances.items():
            entries += self._balances(own, by_account[account], by_hand[account], typed)
        return entries


def _left_open(
    balance: PrintedBalance,
    printed: Iterable[PrintedBalance],
    events: Iterable[Event],
    typed: Mapping[UUID, Decimal],
) -> Decimal:
    """What the rows of these days leave open between the two balances. A typed line that replaced a row counts.

    Another file of the same account and days, such as a CSV beside its PDF, adds its rows.
    """
    of_the_days = {
        other.statement_id
        for other in printed
        if (other.account_id, other.start, other.end) == (balance.account_id, balance.start, balance.end)
    }
    moved = sum(
        typed.get(event.id, signed(event))
        for event in events
        if event.first.account_id == balance.account_id and any(row.statement_id in of_the_days for row in event.rows)
    )
    return to_money(balance.closing - balance.opening - moved)


def booked_by_hand(
    events: Iterable[Event], hand: Iterable[HandLine], printed: Sequence[PrintedBalance], near_days: int = 3
) -> dict[UUID, Decimal]:
    """The events that a person already booked by hand, with the typed amount. They are not booked again.

    A line and a row of one account and about one day are one event when their amounts are equal. They are one event
    too when the difference is exactly what a file leaves open between its balances: the row was read wrong.
    """
    events = sorted(events, key=lambda event: (event.first.on, str(event.id)))
    free = list(hand)
    typed: dict[UUID, Decimal] = {}

    def take(event: Event, amount: Decimal) -> None:
        row = event.first
        near = (
            line
            for line in free
            if line.account_id == row.account_id and line.amount == amount and abs((line.on - row.on).days) <= near_days
        )
        if line := min(near, key=lambda line: abs((line.on - row.on).days), default=None):
            typed[event.id] = line.amount
            free.remove(line)

    for event in events:
        take(event, signed(event))
    for balance in sorted(printed, key=lambda balance: (balance.end, balance.start)):
        if not free or not (left_open := _left_open(balance, printed, events, typed)):
            continue
        for event in events:
            if event.id in typed or event.first.account_id != balance.account_id:
                continue
            if any(row.statement_id == balance.statement_id for row in event.rows):
                take(event, signed(event) + left_open)
                if event.id in typed:
                    break
    return typed
