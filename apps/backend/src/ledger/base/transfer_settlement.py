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

# How long money can be between two accounts: a payment over a holiday weekend, or a wire abroad.
TRANSFER_WINDOW_DAYS = 7


class TransferOutcome(StrEnum):
    # The other side is a row of another own account: neither income nor spending.
    OWN_TRANSFER = "own_transfer"
    # Another own account starts later, so its opening balance already holds the money.
    IN_OPENING_BALANCE = "in_opening_balance"
    # Every other own account covers those days, and none has the other side.
    LEFT_THE_BOOKS = "left_the_books"
    # The entry of the other side names this account, so it already moved the money on both of them.
    BOOKED_TWICE = "booked_twice"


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
    # Someone said where the money went, or that it is an own transfer, so it never counts as income or spending.
    is_named: bool = False
    # The own account that the entry itself has on the other side.
    other_account_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class TransferSettlement:
    """What the book adds to one row. ``other_entry_id`` is the row on the other side, if there is one."""

    entry_id: UUID
    outcome: TransferOutcome
    on: date
    other_entry_id: UUID | None = None


Periods = Collection[tuple[date, date]]


def settle_transfers(
    rows: Iterable[MovedMoney], periods_by_account: Mapping[UUID, Periods]
) -> list[TransferSettlement]:
    """Decide every row. A leg that is absent from the answer is still on its way, or meets another leg."""
    rows = list(rows)
    settlements: list[TransferSettlement] = []
    met: set[UUID] = set()
    for sent, received in _pair(rows):
        met |= {sent.entry_id, received.entry_id}
        if sent.other_account_id or received.other_account_id:
            twice, once = (received, sent) if sent.other_account_id else (sent, received)
            settlements.append(
                TransferSettlement(twice.entry_id, TransferOutcome.BOOKED_TWICE, twice.on, once.entry_id)
            )
            continue
        for row, other in ((sent, received), (received, sent)):
            if not row.is_leg:
                settlements.append(
                    TransferSettlement(row.entry_id, TransferOutcome.OWN_TRANSFER, row.on, other.entry_id)
                )
    for row in rows:
        if row.is_leg and row.entry_id not in met:
            settlement = _settle_alone(row, periods_by_account)
            if settlement is not None:
                settlements.append(settlement)
    return settlements


def _doubt(row: MovedMoney) -> int:
    return 0 if row.other_account_id else 1 if row.is_leg else 2


def _pair(rows: list[MovedMoney]) -> list[tuple[MovedMoney, MovedMoney]]:
    """Match each amount that went out with the same amount that came into another account.

    The rows that say most about their other side go first, and then the closest in time.

    Two rows that nobody could name may agree by chance. That moves no total but the two that hold unnamed
    money, by one amount each, so net income and net worth stay as they are.
    """
    out_by_amount: dict[tuple[str, Decimal], list[MovedMoney]] = defaultdict(list)
    in_by_amount: dict[tuple[str, Decimal], list[MovedMoney]] = defaultdict(list)
    for row in rows:
        side = in_by_amount if row.amount > 0 else out_by_amount
        side[(row.currency, abs(row.amount))].append(row)
    candidates = [
        (_doubt(sent) + _doubt(received), days, sent.on, str(sent.entry_id), str(received.entry_id))
        for key, sent_rows in out_by_amount.items()
        for sent in sent_rows
        for received in in_by_amount.get(key, ())
        if sent.account_id != received.account_id
        and sent.other_account_id in (None, received.account_id)
        and received.other_account_id in (None, sent.account_id)
        and (days := abs((sent.on - received.on).days)) <= TRANSFER_WINDOW_DAYS
    ]
    by_name = {str(row.entry_id): row for row in rows}
    pairs: list[tuple[MovedMoney, MovedMoney]] = []
    taken: set[str] = set()
    for *_, sent_name, received_name in sorted(candidates):
        if taken.isdisjoint((sent_name, received_name)):
            taken |= {sent_name, received_name}
            pairs.append((by_name[sent_name], by_name[received_name]))
    return pairs


def _covers(periods: Periods, day: date) -> bool:
    return any(start <= day <= end for start, end in periods)


def _settle_alone(row: MovedMoney, periods_by_account: Mapping[UUID, Periods]) -> TransferSettlement | None:
    if not _covers(periods_by_account.get(row.account_id, ()), row.on):
        return None  # the statement of the row is not in the books yet, so the books cannot answer
    window = [row.on + timedelta(days=offset) for offset in range(-TRANSFER_WINDOW_DAYS, TRANSFER_WINDOW_DAYS + 1)]
    starts_later: list[date] = []
    may_still_come = False
    for account_id, periods in periods_by_account.items():
        if account_id == row.account_id:
            continue
        unseen = next((day for day in window if not _covers(periods, day)), None)
        if unseen is None:
            continue
        later = [start for start, _ in periods if start > unseen]
        if later:
            starts_later.append(min(later))
        else:
            may_still_come = True
    if starts_later:
        # Until that account starts, the money is on its way.
        return TransferSettlement(row.entry_id, TransferOutcome.IN_OPENING_BALANCE, max(row.on, min(starts_later)))
    if may_still_come or row.is_named:
        return None
    return TransferSettlement(row.entry_id, TransferOutcome.LEFT_THE_BOOKS, row.on)
