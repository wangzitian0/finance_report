"""Which account a statement without an account number belongs to, worked out by hand."""

from __future__ import annotations

import pytest

from src.extraction.base.account_of_history import (
    only_owes,
)
from src.extraction.base.shared_days import Listing
from tests.extraction.test_shared_days import _listing

pytestmark = pytest.mark.uc("UC-15")


@pytest.mark.parametrize(
    ("statement", "card"),
    [
        pytest.param(_listing((5, 1), (5, 31), 0, (5, 6, -210), (5, 24, 65)), True, id="the-first-bill-of-a-card"),
        pytest.param(_listing((5, 1), (5, 31), 0, (5, 6, 65), (5, 6, -210)), True, id="any-order-within-a-day"),
        pytest.param(_listing((5, 1), (5, 31), 0, (5, 6, 400), (5, 7, -401)), False, id="money-came-in-first"),
        pytest.param(_listing((5, 1), (5, 31), 0, (5, 6, -210), (5, 24, 210)), False, id="nothing-is-owed"),
        pytest.param(_listing((5, 1), (5, 31), 100, (5, 6, -210)), False, id="an-overdraft"),
    ],
)
def test_the_first_bill_of_a_card_never_shows_money(statement: Listing, card: bool) -> None:
    assert only_owes(statement) is card
