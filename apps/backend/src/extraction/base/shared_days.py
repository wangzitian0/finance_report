"""Which rows of several statements of one account are the same event.

Statements of one account often list the same days: the last day of a month is on two of them, a quarter repeats its
months, and one month is saved twice. Words do not tell equal rows apart, because two files word a row differently.
The balances do: the later statement opens with what the earlier one held at that moment, and from there on both
list the same amounts on the same days.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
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
    """Rows of one day and amount, by the statement that lists them, and how many events they are."""

    row_ids_by_statement: tuple[tuple[UUID, ...], ...]
    events: int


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


@dataclass(slots=True)
class _Event:
    row_ids: set[UUID]
    # The numbers of the statements that list it.
    on: set[int]


def _events(rows: Mapping[int, Sequence[UUID]], shared: Mapping[tuple[int, int], int | None]) -> list[_Event]:
    """Sort the rows of one day and amount into events.

    ``shared`` says how many events two statements have in common, or ``None`` when nobody can tell. A row that is
    stored once is one event on every statement that lists it. Two rows of one statement never are.
    """
    listed_on: dict[UUID, set[int]] = defaultdict(set)
    for number, row_ids in rows.items():
        for row_id in row_ids:
            listed_on[row_id].add(number)
    events = [_Event({row_id}, numbers) for row_id, numbers in listed_on.items()]

    def in_common(one: int, other: int) -> int:
        return sum(one in event.on and other in event.on for event in events)

    def may_join(first: _Event, second: _Event) -> bool:
        return first.on.isdisjoint(second.on) and all(
            (most := shared[min(one, other), max(one, other)]) is None or in_common(one, other) < most
            for one in first.on
            for other in second.on
        )

    for one, other in combinations(sorted(rows), 2):
        for _ in range((shared[one, other] or 0) - in_common(one, other)):
            pair = max(
                (
                    (first, second)
                    for first in events
                    for second in events
                    if one in first.on and other in second.on and may_join(first, second)
                ),
                # An event that more statements list leaves fewer choices for the next ones.
                key=lambda pair: len(pair[0].on) + len(pair[1].on),
                default=None,
            )
            if pair is None:
                break
            first, second = pair
            first.row_ids |= second.row_ids
            first.on |= second.on
            events.remove(second)
    return events


def rows_of_equal_events(listings: Sequence[Listing]) -> list[RowsOfEqualEvents]:
    """The rows of one account that are on several statements, each group with the number of its events.

    The groups are the same for every order of the statements, and list the rows of the earliest statement first.
    """
    listings = sorted(listings, key=lambda listing: (listing.start, listing.end, str(listing.statement_id)))
    rows: dict[_Key, dict[int, list[UUID]]] = defaultdict(lambda: defaultdict(list))
    for number, listing in enumerate(listings):
        for row in sorted(listing.rows, key=lambda row: str(row.row_id)):
            rows[(row.on, row.amount)][number].append(row.row_id)
    shared = {
        (one, other): shared_events(first, second)
        for (one, first), (other, second) in combinations(enumerate(listings), 2)
    }

    groups: list[RowsOfEqualEvents] = []
    for key, of_key in rows.items():
        in_common = {
            pair: None if (counts := shared[pair]) is None else counts[key] for pair in combinations(sorted(of_key), 2)
        }
        events = _events(of_key, in_common)
        stored_twice = [event.row_ids for event in events if len(event.row_ids) > 1]
        if stored_twice:
            repeated = set().union(*stored_twice)
            groups.append(
                RowsOfEqualEvents(
                    tuple(
                        tuple(row_id for row_id in row_ids if row_id in repeated)
                        for _, row_ids in sorted(of_key.items())
                    ),
                    len(stored_twice),
                )
            )
    return groups
