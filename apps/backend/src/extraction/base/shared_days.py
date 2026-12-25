"""Which rows of several statements of one account are the same event.

Statements of one account often list the same days: the last day of a month is on two of them, a quarter repeats its
months, and one month is saved twice. Words do not tell equal rows apart, because two files word a row differently.
The balances do: the later statement opens with what the earlier one held at that moment, and from there on both
list the same amounts on the same days.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.audit import STATEMENT_BALANCE_TOLERANCE


@dataclass(frozen=True, slots=True)
class ListedRow:
    row_id: UUID
    on: date
    # Above zero when the money came in.
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Listing:
    """What one statement shows of one account in one currency."""

    statement_id: UUID
    start: date
    end: date
    opening: Decimal
    closing: Decimal
    rows: tuple[ListedRow, ...]


_Key = tuple[date, Decimal]


def _keys(rows: Sequence[ListedRow]) -> Counter[_Key]:
    return Counter((row.on, row.amount) for row in rows)


def _net(keys: Counter[_Key]) -> Decimal:
    return sum((amount * count for (_, amount), count in keys.items()), Decimal("0"))


def agree(one: Decimal, other: Decimal | int) -> bool:
    return abs(one - other) <= STATEMENT_BALANCE_TOLERANCE


def is_whole(listing: Listing) -> bool:
    return agree(listing.opening + _net(_keys(listing.rows)), listing.closing) and all(
        listing.start <= row.on <= listing.end for row in listing.rows
    )


def rows_on_days_of_both(one: Listing, other: Listing) -> tuple[Counter[_Key], Counter[_Key]]:
    start, end = max(one.start, other.start), min(one.end, other.end)
    of_one, of_other = (_keys([row for row in listing.rows if start <= row.on <= end]) for listing in (one, other))
    return of_one, of_other


def shared_events(first: Listing, second: Listing) -> Counter[_Key] | None:
    """How many events of each day and amount both statements list. ``None``: they do not show one history.

    The later statement may go on in the middle of its first day, and either may have been saved in the middle of its
    last day. On every other day that both cover they list the same rows.
    """
    early, late = sorted((first, second), key=lambda listing: (listing.start, listing.end, str(listing.statement_id)))
    if late.start > early.end:
        return Counter()
    if not (is_whole(early) and is_whole(late)):
        return None
    of_early, of_late = rows_on_days_of_both(early, late)
    both = of_early & of_late
    before = early.opening + _net(_keys([row for row in early.rows if row.on < late.start]))
    if agree(late.opening, early.closing) and not (both and agree(late.opening, before)):
        # It goes on where the earlier one stops, so an equal row on that day is another event. The books cannot show
        # that when the two are stored as one row.
        stored_once = {row.row_id for row in early.rows} & {row.row_id for row in late.rows}
        return Counter() if not stored_once and all(row.on >= early.end for row in late.rows) else None
    # What only the earlier one lists came before the later one begins, or after that one was saved.
    only_early = of_early - both
    came_before = Counter({key: count for key, count in only_early.items() if key[0] == late.start})
    if not agree(late.opening, before + _net(came_before)):
        if not agree(late.opening, before):
            return None
        came_before = Counter()
    ends_first = {day for day, _ in only_early - came_before}
    ends_last = {day for day, _ in of_late - both}
    if ends_first - {late.end} or ends_last - {early.end} or ends_first & ends_last:
        return None
    return both


def last_listing(first: Listing, second: Listing) -> Listing | None:
    """The one that shows the account later on. ``None``: they do not show one history."""
    if shared_events(first, second) is None:
        return None
    return max(first, second, key=lambda listing: (listing.end, sum(row.on == listing.end for row in listing.rows)))
