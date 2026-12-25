"""Which rows of several statements of one account are the same event, worked out by hand."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from src.extraction.base.shared_days import (
    ListedRow,
    Listing,
    last_listing,
    shared_events,
)

pytestmark = pytest.mark.uc("UC-15")


def _listing(start: tuple, end: tuple, opening: int, *rows: tuple, closing: int | None = None) -> Listing:
    """Rows are (month, day, amount), or (month, day, amount, row id)."""
    listed = tuple(
        ListedRow(row[3] if len(row) > 3 else uuid4(), date(2026, row[0], row[1]), Decimal(row[2])) for row in rows
    )
    total = opening + sum(row.amount for row in listed)
    return Listing(uuid4(), date(2026, *start), date(2026, *end), Decimal(opening), Decimal(closing or total), listed)


MAY = _listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 31, -5), (5, 31, -5))


def test_two_payments_of_one_day_that_are_stored_as_one_row_are_not_two_statements_of_one_history() -> None:
    row = UUID(int=1)
    morning = _listing((5, 1), (5, 31), 100, (5, 31, -5, row))
    evening = _listing((5, 31), (6, 30), 95, (5, 31, -5, row))

    assert shared_events(morning, evening) is None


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
