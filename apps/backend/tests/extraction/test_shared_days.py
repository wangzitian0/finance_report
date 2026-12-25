"""Which rows of several statements of one account are the same event, worked out by hand."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from itertools import permutations
from uuid import UUID, uuid4

import pytest

from src.extraction.base.shared_days import ListedRow, Listing, last_listing, rows_of_equal_events, shared_events

pytestmark = pytest.mark.uc("UC-15")


def _listing(start: tuple, end: tuple, opening: int, *rows: tuple, closing: int | None = None) -> Listing:
    """Rows are (month, day, amount), or (month, day, amount, row id)."""
    listed = tuple(
        ListedRow(row[3] if len(row) > 3 else uuid4(), date(2026, row[0], row[1]), Decimal(row[2])) for row in rows
    )
    total = opening + sum(row.amount for row in listed)
    return Listing(uuid4(), date(2026, *start), date(2026, *end), Decimal(opening), Decimal(closing or total), listed)


def _events(*listings: Listing) -> list[tuple[int, int]]:
    """For each group: how many rows, and how many events."""
    return sorted(
        (len({row_id for row_ids in group.row_ids_by_statement for row_id in row_ids}), group.events)
        for group in rows_of_equal_events(listings)
    )


MAY = _listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 31, -5), (5, 31, -5))


@pytest.mark.parametrize(
    ("other", "groups"),
    [
        # From 00:00 of the last day of May: both rows of that day are on both.
        (_listing((5, 31), (6, 30), 1100, (5, 31, -5), (5, 31, -5), (6, 2, 7)), [(4, 2)]),
        # From between the two rows of that day: one of them is on both.
        (_listing((5, 31), (6, 30), 1095, (5, 31, -5), (6, 2, 7)), [(2, 1)]),
        # From after both of them. Another payment of the same amount came the same day.
        (_listing((5, 31), (6, 30), 1090, (5, 31, -5), (6, 2, 7)), []),
        # Saved between the two rows of the last day.
        (_listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 31, -5)), [(2, 1), (2, 1)]),
        (_listing((5, 1), (6, 30), 1000, (5, 8, 100), (5, 31, -5), (5, 31, -5), (6, 2, 7)), [(2, 1), (4, 2)]),
        # The day after.
        (_listing((6, 1), (6, 30), 1090, (6, 2, 7)), []),
    ],
)
def test_statements_that_agree_on_the_shared_days(other: Listing, groups: list) -> None:
    assert shared_events(MAY, other) is not None
    assert _events(MAY, other) == _events(other, MAY) == groups


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(_listing((5, 31), (6, 30), 7000, (5, 31, -5), (5, 31, -5)), id="another-balance"),
        pytest.param(_listing((5, 8), (6, 30), 1000, (5, 31, -5), (5, 31, -5)), id="a-row-is-missing-in-the-middle"),
        pytest.param(_listing((5, 8), (6, 30), 1000, (5, 8, 100), (5, 9, 1), (5, 31, -5)), id="a-row-more"),
        pytest.param(_listing((5, 31), (6, 30), 1100, (5, 31, -5), (5, 31, -5), closing=9), id="does-not-add-up"),
        pytest.param(_listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 31, -9)), id="two-endings-of-one-day"),
    ],
)
def test_statements_that_disagree_share_nothing(other: Listing) -> None:
    assert shared_events(MAY, other) is None
    assert last_listing(MAY, other) is None
    assert _events(MAY, other) == []


def test_two_payments_of_one_day_that_are_stored_as_one_row_are_not_two_statements_of_one_history() -> None:
    row = UUID(int=1)
    morning = _listing((5, 1), (5, 31), 100, (5, 31, -5, row))
    evening = _listing((5, 31), (6, 30), 95, (5, 31, -5, row))

    assert shared_events(morning, evening) is None


@pytest.mark.parametrize("numbers", permutations((1, 2, 3)))
def test_a_row_that_is_stored_once_is_the_same_event_on_each_statement(numbers: tuple[int, ...]) -> None:
    """Two payments of one day and amount. The order of the row ids must not decide which rows are one event."""
    grab, kopi, reworded = (UUID(int=number) for number in numbers)
    may = _listing((5, 1), (5, 31), 1000, (5, 31, -5, grab), (5, 31, -5, kopi))
    from_between = _listing((5, 31), (6, 30), 995, (5, 31, -5, kopi), (6, 3, -90))
    in_other_words = _listing((5, 31), (7, 31), 995, (5, 31, -5, reworded), (6, 3, -90))

    assert _events(may, from_between) == []
    [group] = [
        group
        for group in rows_of_equal_events([may, from_between, in_other_words])
        if any(kopi in row_ids for row_ids in group.row_ids_by_statement)
    ]
    # The second and the third statement list one and the same payment, which is one of the two of the first.
    assert group.events == 1
    assert {row_id for row_ids in group.row_ids_by_statement for row_id in row_ids} == {kopi, reworded}


def test_two_statements_that_go_on_from_each_other_do_not_join_through_a_third() -> None:
    """One payment before the first file was saved, and one after it. The third file lists both."""
    morning = _listing((5, 1), (5, 31), 1000, (5, 31, -5))
    evening = _listing((5, 31), (6, 30), 995, (5, 31, -5))
    both = _listing((5, 1), (6, 30), 1000, (5, 31, -5), (5, 31, -5))

    for listings in permutations((morning, evening, both)):
        assert _events(*listings) == [(4, 2)]


def test_a_quarter_joins_the_months_that_share_no_day_with_each_other() -> None:
    june = _listing((6, 1), (6, 30), 1090, (6, 2, 7))
    quarter = _listing((5, 1), (6, 30), 1000, (5, 8, 100), (5, 31, -5), (5, 31, -5), (6, 2, 7))

    assert _events(MAY, june, quarter) == _events(quarter, june, MAY) == [(2, 1), (2, 1), (4, 2)]


@pytest.mark.parametrize(
    ("other", "is_later"),
    [
        (_listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 31, -5)), False),
        (_listing((5, 1), (5, 8), 1000, (5, 8, 100)), False),
        (_listing((5, 31), (6, 30), 1100, (5, 31, -5), (5, 31, -5)), True),
    ],
)
def test_the_balance_that_counts_afterwards_is_the_one_of_the_later_listing(other: Listing, is_later: bool) -> None:
    assert last_listing(MAY, other) == last_listing(other, MAY) == (other if is_later else MAY)
