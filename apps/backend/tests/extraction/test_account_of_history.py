"""Which account a statement without an account number belongs to, worked out by hand."""

from __future__ import annotations

import pytest

from src.extraction.base.account_of_history import AnotherAccount, account_of_history, only_owes
from src.extraction.base.shared_days import Listing
from tests.extraction.test_shared_days import _listing

pytestmark = pytest.mark.uc("UC-15")

NEW, NOT_KNOWN = AnotherAccount.NEW, AnotherAccount.NOT_KNOWN
CURRENT_MAY = _listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 20, -30))
SAVINGS_MAY = _listing((5, 1), (5, 31), 8000, (5, 8, 500), (5, 31, 4))
SAVINGS_JUNE = _listing((6, 1), (6, 30), 8504, (6, 30, 5))
EMPTY_MAY = _listing((5, 1), (5, 31), 0)


@pytest.mark.parametrize(
    ("statement", "account"),
    [
        pytest.param(_listing((6, 1), (6, 30), 1070, (6, 2, 7)), "current", id="opens-with-the-last-balance"),
        pytest.param(_listing((8, 1), (8, 31), 1070, (8, 2, 7)), "current", id="a-month-without-a-row-is-missing"),
        pytest.param(_listing((4, 1), (4, 30), 900, (4, 2, 100)), "current", id="closes-with-the-first-balance"),
        pytest.param(_listing((5, 20), (6, 30), 1100, (5, 20, -30)), "current", id="lists-the-same-days"),
        pytest.param(SAVINGS_MAY, NEW, id="another-balance-and-other-rows"),
        pytest.param(_listing((5, 31), (6, 30), 8000, (6, 2, 7)), NEW, id="another-balance-on-the-shared-day"),
        pytest.param(EMPTY_MAY, NEW, id="an-empty-account-beside-one-with-rows"),
        # One row of three was read wrong. A second account would show the whole balance twice.
        pytest.param(
            _listing((5, 1), (5, 31), 1000, (5, 8, 100), (5, 20, -80)), "current", id="one-row-of-two-differs"
        ),
        # The same rows a day later: one export has the day of the booking, the other the day of the purchase.
        pytest.param(
            _listing((5, 5), (6, 30), 1000, (5, 9, 100), (5, 21, -30), (6, 2, 7), closing=1077),
            "current",
            id="another-kind-of-date",
        ),
        pytest.param(
            _listing((5, 1), (5, 31), 0, (5, 9, 100), (5, 21, -30)), "current", id="counts-from-zero-by-another-date"
        ),
        # Nothing says that it is another account: it may miss the months between.
        pytest.param(_listing((8, 1), (8, 31), 4000, (8, 2, 7)), "current", id="months-are-missing"),
        # It does not add up, so its balances prove nothing.
        pytest.param(_listing((5, 1), (5, 31), 8000, (5, 8, 500), closing=9), "current", id="does-not-add-up"),
    ],
)
def test_beside_one_account(statement: Listing, account: object) -> None:
    assert account_of_history(statement, {"current": [CURRENT_MAY]}) == account


@pytest.mark.parametrize(
    ("statement", "account"),
    [
        pytest.param(SAVINGS_JUNE, "savings", id="goes-on-with-one"),
        pytest.param(_listing((5, 1), (5, 31), 20, (5, 9, 1)), NEW, id="neither"),
        pytest.param(_listing((8, 1), (8, 31), 4000, (8, 2, 7)), NOT_KNOWN, id="either"),
    ],
)
def test_beside_two_accounts(statement: Listing, account: object) -> None:
    assert account_of_history(statement, {"current": [CURRENT_MAY], "savings": [SAVINGS_MAY]}) == account


def test_a_file_of_the_pile_joins_two_others() -> None:
    """June of the savings account comes first. Only May, which still waits, shows that it is not the current one."""
    held = {"current": [CURRENT_MAY]}

    assert account_of_history(SAVINGS_JUNE, held) == "current"
    assert account_of_history(SAVINGS_JUNE, held, [SAVINGS_JUNE, SAVINGS_MAY]) is NEW


def test_the_first_statement_has_no_account_to_go_on_with() -> None:
    assert account_of_history(CURRENT_MAY, {}) is NEW


def test_two_accounts_that_were_empty_are_not_one() -> None:
    """Both open with 0.00, which every new account does."""
    june = _listing((6, 1), (6, 30), 0, (6, 2, 7))

    assert account_of_history(june, {"one": [EMPTY_MAY], "two": [EMPTY_MAY]}) is NOT_KNOWN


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
