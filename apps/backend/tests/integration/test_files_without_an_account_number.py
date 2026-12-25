"""Files that do not print the number of their account. Each lands in the account whose history it goes on with.

Two accounts of one bank, worked out by hand:

                 opens     January            February           March
    current      1000.00   SALARY +3000.00    TO SAVINGS -500    RENT -900.00
                           closes 4000.00     closes 3500.00     closes 2600.00
    savings      8000.00   INTEREST +4.00     FROM CURRENT +500  INTEREST +5.00
                           closes 8004.00     closes 8504.00     closes 8509.00

Income 3009.00, spending 900.00.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_user_case_journeys import (
    _approve,
    _balances,
    _bank_csv,
    _income,
    _money,
    _totals,
    _upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-15")]

CURRENT = [
    ("2026-01-01", "2026-01-31", "1000.00", "4000.00", [("2026-01-25", "SALARY ACME", "", "3000.00")]),
    ("2026-02-01", "2026-02-28", "4000.00", "3500.00", [("2026-02-05", "TRANSFER TO SAVINGS", "500.00", "")]),
    ("2026-03-01", "2026-03-31", "3500.00", "2600.00", [("2026-03-02", "GIRO RENT", "900.00", "")]),
]
SAVINGS = [
    ("2026-01-01", "2026-01-31", "8000.00", "8004.00", [("2026-01-31", "INTEREST", "", "4.00")]),
    ("2026-02-01", "2026-02-28", "8004.00", "8504.00", [("2026-02-05", "TRANSFER FROM CURRENT", "", "500.00")]),
    ("2026-03-01", "2026-03-31", "8504.00", "8509.00", [("2026-03-31", "INTEREST", "", "5.00")]),
]
FILES = [*(("current", month) for month in range(3)), *(("savings", month) for month in range(3))]
BY_MONTH = [0, 3, 1, 4, 2, 5]
BY_ACCOUNT = [0, 1, 2, 3, 4, 5]
# March of the savings account before the months that lead to it.
MIXED = [0, 5, 2, 4, 1, 3]


async def _put(client: AsyncClient, file: tuple[str, int]) -> str:
    account, month = file
    start, end, opening, closing, rows = {"current": CURRENT, "savings": SAVINGS}[account][month]
    return await _upload(client, f"{account}-{month}.csv", _bank_csv(start, end, opening, closing, rows), "DBS")


async def _take(client: AsyncClient, statement: str) -> None:
    approved = await _approve(client, statement, create_account_if_missing=True, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text


async def _assert_two_accounts(client: AsyncClient) -> None:
    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("DBS")}
    assert sorted(held.values()) == [Decimal("2600.00"), Decimal("8509.00")], held
    income = await _income(client, "2026-01-01", "2026-03-31")
    assert _totals(income) == _money("3009.00", "900.00", "2109.00")


@pytest.mark.parametrize("order", [BY_MONTH, BY_ACCOUNT, MIXED], ids=["by-month", "by-account", "mixed"])
async def test_a_pile_of_files_lands_in_two_accounts(client: AsyncClient, order: list[int]) -> None:
    """Every file is uploaded before the first one is approved."""
    statements = [await _put(client, FILES[number]) for number in order]
    for statement in statements:
        await _take(client, statement)

    await _assert_two_accounts(client)


@pytest.mark.parametrize("order", [BY_MONTH, BY_ACCOUNT], ids=["by-month", "by-account"])
async def test_files_that_come_one_at_a_time_land_in_two_accounts(client: AsyncClient, order: list[int]) -> None:
    for number in order:
        await _take(client, await _put(client, FILES[number]))

    await _assert_two_accounts(client)


async def test_a_missing_month_stays_in_the_only_account(client: AsyncClient) -> None:
    """Nothing says that March is of another account. The gap entry shows what February would have explained."""
    for number in (0, 2):
        await _take(client, await _put(client, FILES[number]))

    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("DBS")}
    assert held == {"DBS": Decimal("2600.00")}


async def test_a_file_that_may_be_of_two_accounts_waits_for_the_person(client: AsyncClient) -> None:
    for number in (0, 3):
        await _take(client, await _put(client, FILES[number]))
    later = _bank_csv("2026-05-01", "2026-05-31", "70.00", "60.00", [("2026-05-02", "KOPI", "10.00", "")])
    statement = await _upload(client, "may.csv", later, "DBS")

    asked = await _approve(client, statement, create_account_if_missing=True, auto_fill_default_categories=True)

    assert asked.status_code == 400, asked.text
    assert "more than one of your DBS accounts" in asked.json()["detail"]


def _with_number(content: bytes, line: str) -> bytes:
    """The export with a line above its table that names the account."""
    return f"{line}\n\n".encode() + content


def _file(account: str, month: int) -> bytes:
    start, end, opening, closing, rows = {"current": CURRENT, "savings": SAVINGS}[account][month]
    return _bank_csv(start, end, opening, closing, rows)


NUMBERS = {
    "current": "Account Details For:,DBS Multiplier Account 012-345678-9",
    "savings": "Account Number: 0987654321",
}


async def test_the_line_above_the_table_names_the_account(client: AsyncClient) -> None:
    """May of the savings account goes on with nothing, but its file says whose it is."""
    for account, month in (("current", 0), ("savings", 0), ("current", 1), ("savings", 1)):
        content = _with_number(_file(account, month), NUMBERS[account])
        await _take(client, await _upload(client, f"{account}-{month}.csv", content, "DBS"))
    later = _bank_csv("2026-05-01", "2026-05-31", "70.00", "60.00", [("2026-05-02", "KOPI", "10.00", "")])
    await _take(client, await _upload(client, "may.csv", _with_number(later, NUMBERS["savings"]), "DBS"))

    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("DBS")}
    assert held == {"DBS ••6789": Decimal("3500.00"), "DBS ••4321": Decimal("60.00")}


@pytest.mark.parametrize("numbered", [0, 1, 2], ids=["january", "february", "march"])
async def test_a_file_with_a_number_goes_on_with_the_account_of_files_without(
    client: AsyncClient, numbered: int
) -> None:
    """One account. Only one of its three files prints the number."""
    for month in range(3):
        content = _file("current", month)
        if month == numbered:
            content = _with_number(content, NUMBERS["current"])
        await _take(client, await _upload(client, f"{month}.csv", content, "DBS"))

    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("DBS")}
    assert list(held.values()) == [Decimal("2600.00")], held


async def test_a_file_without_a_number_is_not_put_into_the_only_numbered_account(client: AsyncClient) -> None:
    for account, month in FILES:
        content = _file(account, month)
        if account == "current":
            content = _with_number(content, NUMBERS["current"])
        await _take(client, await _upload(client, f"{account}-{month}.csv", content, "DBS"))

    await _assert_two_accounts(client)
