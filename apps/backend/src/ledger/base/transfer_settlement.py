"""Where the other side of a transfer is, decided from the whole book.

One statement row cannot show whether its money went to an own account: only the other accounts can. So the
decision is a function of every row and of the days that the statements cover. It does not depend on the order
in which the statements came in, and one more statement can change it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from src.ledger.base.processing import FX_BASE_SPREAD_TOLERANCE

# How long money can be between two accounts: a payment over a holiday weekend, or a wire abroad.
TRANSFER_WINDOW_DAYS = 7
# A card shows a payment on the day it was made, and the bank after the weekend. So money can arrive before it left.
EARLY_ARRIVAL_DAYS = 3


class TransferOutcome(StrEnum):
    # The other side is a row of another own account: the money was in transit between the two rows.
    OWN_TRANSFER = "own_transfer"
    # The first balance of another own account after those days already holds the money.
    IN_OPENING_BALANCE = "in_opening_balance"
    # No other own account can have the other side.
    LEFT_THE_BOOKS = "left_the_books"
    # Another statement of the same account lists the row too, and its entry stands for both.
    ALREADY_BOOKED = "already_booked"


@dataclass(frozen=True, slots=True)
class MovedMoney:
    """A booked statement row whose other side is open (a transfer leg, or a row that nobody could name), or
    is another own account that has statements too."""

    entry_id: UUID
    account_id: UUID
    on: date
    # In the currency of the account. Above zero when the money came in.
    amount: Decimal
    currency: str
    is_leg: bool
    # What the entry moved on the other side, without a sign and in the base currency.
    in_transit: Decimal
    # Someone said that it is an own transfer, or it paid a loan or an investment. Only its other side settles it.
    is_named: bool = False
    # The model was not sure that it is a transfer. Only its other side shows that it is one.
    is_guess: bool = False
    # The own account that the entry itself has on the other side.
    other_account_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class TransferSettlement:
    """What the book adds to one row. ``other_entry_id`` is the row on the other side, if there is one."""

    entry_id: UUID
    outcome: TransferOutcome
    on: date
    other_entry_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class RepeatedRows:
    """Rows, by the statement that lists them, of which some are the same event, and how many events they are."""

    row_ids_by_statement: tuple[tuple[UUID, ...], ...]
    events: int

    @property
    def row_ids(self) -> tuple[UUID, ...]:
        """Each row once, those of the first statement first."""
        return tuple(dict.fromkeys(row_id for row_ids in self.row_ids_by_statement for row_id in row_ids))

    def events_covered(self, covered: Mapping[UUID, UUID]) -> int:
        """How many events other entries stand for. Rows of several statements may share the entry of one event."""
        return sum(
            max(sum(covered.get(row_id) == entry_id for row_id in row_ids) for row_ids in self.row_ids_by_statement)
            for entry_id in {covered[row_id] for row_id in self.row_ids if row_id in covered}
        )


Periods = Collection[tuple[date, date]]


def settle_transfers(
    rows: Iterable[MovedMoney], periods_by_account: Mapping[UUID, Periods]
) -> list[TransferSettlement]:
    """Decide every row. A leg that is absent from the answer is still on its way, or meets another leg."""
    rows = list(rows)
    pairs = _pair(rows)
    met = {row.entry_id for pair in pairs for row in pair}
    met |= _legs_in_two_currencies([row for row in rows if row.is_leg and row.entry_id not in met])
    settlements = [
        # The entry of a leg moved its money to the transit account already.
        TransferSettlement(row.entry_id, TransferOutcome.OWN_TRANSFER, row.on, other.entry_id)
        for sent, received in pairs
        for row, other in ((sent, received), (received, sent))
        if not row.is_leg
    ]
    for row in rows:
        if row.is_leg and not row.is_named and row.entry_id not in met:
            settlement = _settle_alone(row, periods_by_account)
            if settlement is not None:
                settlements.append(settlement)
    return settlements


def _doubt(row: MovedMoney) -> int:
    return 0 if row.other_account_id else 1 if row.is_leg else 2


def _days_between(sent: MovedMoney, received: MovedMoney) -> int | None:
    days = (received.on - sent.on).days
    return days if -EARLY_ARRIVAL_DAYS <= days <= TRANSFER_WINDOW_DAYS else None


def _pair(rows: list[MovedMoney]) -> list[tuple[MovedMoney, MovedMoney]]:
    """Match each amount that went out with the same amount that came into another account.

    The rows that say most about their other side go first, and then the closest in time. The row ids decide only
    between rows that are equal in everything else, so the same statements give the same pairs again.

    Rows of equal amount may meet by chance. The balances of the accounts stay right, since each row still moved
    its own account. What changes is income and spending: by one amount each for two rows that nobody could name,
    and by one amount for a row that meets a leg.
    """
    out_by_amount: dict[tuple[str, Decimal], list[MovedMoney]] = defaultdict(list)
    in_by_amount: dict[tuple[str, Decimal], list[MovedMoney]] = defaultdict(list)
    for row in rows:
        side = in_by_amount if row.amount > 0 else out_by_amount
        side[(row.currency, abs(row.amount))].append(row)
    candidates = [
        (sent, received, days)
        for key, sent_rows in out_by_amount.items()
        for sent in sent_rows
        for received in in_by_amount.get(key, ())
        if sent.account_id != received.account_id
        and sent.other_account_id in (None, received.account_id)
        and received.other_account_id in (None, sent.account_id)
        and (days := _days_between(sent, received)) is not None
    ]

    def order(candidate: tuple[MovedMoney, MovedMoney, int]) -> tuple:
        sent, received, days = candidate
        return (
            _doubt(sent) + _doubt(received),
            abs(days),
            days < 0,
            sent.on,
            -(sent.is_named + received.is_named),
            *(str(value) for row in (sent, received) for value in (row.account_id, row.entry_id)),
        )

    pairs: list[tuple[MovedMoney, MovedMoney]] = []
    taken: set[UUID] = set()
    for sent, received, _ in sorted(candidates, key=order):
        if taken.isdisjoint((sent.entry_id, received.entry_id)):
            taken |= {sent.entry_id, received.entry_id}
            pairs.append((sent, received))
    return pairs


def _legs_in_two_currencies(legs: list[MovedMoney]) -> set[UUID]:
    """Legs that may be the two sides of an exchange. They wait for the pairing by exchange rate."""
    return {
        leg.entry_id
        for sent in legs
        if sent.amount < 0
        for received in legs
        if received.amount > 0
        and sent.currency != received.currency
        and sent.account_id != received.account_id
        and _days_between(sent, received) is not None
        and abs(sent.in_transit - received.in_transit)
        <= FX_BASE_SPREAD_TOLERANCE * max(sent.in_transit, received.in_transit)
        for leg in (sent, received)
    }


def _covers(periods: Periods, day: date) -> bool:
    return any(start <= day <= end for start, end in periods)


def _settle_alone(row: MovedMoney, periods_by_account: Mapping[UUID, Periods]) -> TransferSettlement | None:
    if not _covers(periods_by_account.get(row.account_id, ()), row.on):
        return None  # the statement of the row is not in the books yet, so the books cannot answer
    if row.is_guess:
        return TransferSettlement(row.entry_id, TransferOutcome.LEFT_THE_BOOKS, row.on)
    # Money arrives on the day it left or later.
    first = row.on if row.amount < 0 else row.on - timedelta(days=TRANSFER_WINDOW_DAYS)
    window = [first + timedelta(days=offset) for offset in range(TRANSFER_WINDOW_DAYS + 1)]
    first_balances: list[date] = []
    may_still_come = False
    for account_id, periods in periods_by_account.items():
        if account_id == row.account_id:
            continue
        unseen = next((day for day in window if not _covers(periods, day)), None)
        if unseen is None:
            continue
        resumes = min((start for start, _ in periods if start > unseen), default=None)
        if resumes is None:
            may_still_come = True
        elif resumes <= window[-1] + timedelta(days=1) or any(end < unseen for _, end in periods):
            first_balances.append(resumes)
        # Else the account came into the books long after, and says nothing about those days.
    if first_balances:
        # Until that account shows a balance, the money is on its way.
        return TransferSettlement(row.entry_id, TransferOutcome.IN_OPENING_BALANCE, max(row.on, min(first_balances)))
    return None if may_still_come else TransferSettlement(row.entry_id, TransferOutcome.LEFT_THE_BOOKS, row.on)
