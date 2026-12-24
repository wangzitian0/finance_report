"""Which rows of several statements of one account are the same event.

Statements of one account often list the same days: the last day of a month is on two of them, a quarter repeats its
months, and one month is saved twice. Words do not tell equal rows apart, because two files word a row differently.
The balances do: the later statement opens with what the earlier one held at that moment, and from there on both
list the same amounts on the same days.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import combinations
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


@dataclass(frozen=True, slots=True)
class RowsOfEqualEvents:
    """Rows of one day and amount on several statements, and how many events they are."""

    row_ids: tuple[UUID, ...]
    events: int


_Key = tuple[date, Decimal]


def _keys(rows: Sequence[ListedRow]) -> Counter[_Key]:
    return Counter((row.on, row.amount) for row in rows)


def _net(keys: Counter[_Key]) -> Decimal:
    return sum((amount * count for (_, amount), count in keys.items()), Decimal("0"))


def _agree(one: Decimal, other: Decimal) -> bool:
    return abs(one - other) <= STATEMENT_BALANCE_TOLERANCE


def _is_whole(listing: Listing) -> bool:
    return _agree(listing.opening + _net(_keys(listing.rows)), listing.closing) and all(
        listing.start <= row.on <= listing.end for row in listing.rows
    )


def shared_events(first: Listing, second: Listing) -> Counter[_Key] | None:
    """How many events of each day and amount both statements list. ``None``: they do not show one history.

    The later statement may go on in the middle of its first day, and either may have been saved in the middle of its
    last day. On every other day that both cover they list the same rows.
    """
    early, late = sorted((first, second), key=lambda listing: (listing.start, listing.end, str(listing.statement_id)))
    if late.start > early.end:
        return Counter()
    if not (_is_whole(early) and _is_whole(late)):
        return None
    end = min(early.end, late.end)
    of_early = _keys([row for row in early.rows if late.start <= row.on <= end])
    of_late = _keys([row for row in late.rows if row.on <= end])
    both = of_early & of_late
    before = early.opening + _net(_keys([row for row in early.rows if row.on < late.start]))
    if _agree(late.opening, early.closing) and not (both and _agree(late.opening, before)):
        # It goes on where the earlier one stops, so an equal row on that day is another event. The books cannot show
        # that when the two are stored as one row.
        stored_once = {row.row_id for row in early.rows} & {row.row_id for row in late.rows}
        return Counter() if not stored_once and all(row.on >= early.end for row in late.rows) else None
    # What only the earlier one lists came before the later one begins, or after that one was saved.
    only_early = of_early - both
    came_before = Counter({key: count for key, count in only_early.items() if key[0] == late.start})
    if not _agree(late.opening, before + _net(came_before)):
        if not _agree(late.opening, before):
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


def rows_of_equal_events(listings: Sequence[Listing]) -> list[RowsOfEqualEvents]:
    """The rows of one account that are on several statements, each group with the number of its events.

    The groups are the same for every order of the statements, and list the rows of the earliest statement first.
    """
    listings = sorted(listings, key=lambda listing: (listing.start, listing.end, str(listing.statement_id)))
    rows: dict[_Key, dict[int, list[UUID]]] = defaultdict(lambda: defaultdict(list))
    for number, listing in enumerate(listings):
        for row in sorted(listing.rows, key=lambda row: str(row.row_id)):
            rows[(row.on, row.amount)][number].append(row.row_id)
    # The nth row of a day and amount on one statement, and the nth on another one, are one event.
    same: dict[_Key, list[tuple[tuple[int, int], tuple[int, int]]]] = defaultdict(list)
    for (one, first), (other, second) in combinations(enumerate(listings), 2):
        for key, count in (shared_events(first, second) or Counter()).items():
            same[key] += [((one, nth), (other, nth)) for nth in range(count)]

    groups: list[RowsOfEqualEvents] = []
    for key, links in same.items():
        event_of = {(number, nth): (number, nth) for number, ids in rows[key].items() for nth in range(len(ids))}
        for one, other in links:
            kept, joined = sorted((event_of[one], event_of[other]))
            event_of = {row: kept if event == joined else event for row, event in event_of.items()}
        # A statement that shares none of these rows has events of its own.
        shared = {event_of[row] for link in links for row in link}
        listed = [row for row, event in event_of.items() if event in shared]
        row_ids = tuple(dict.fromkeys(rows[key][number][nth] for number, nth in listed))
        if len(row_ids) > len(shared):
            groups.append(RowsOfEqualEvents(row_ids, len(shared)))
    return groups
