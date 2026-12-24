"""Statements of one account often list the same days. Each event is in the reports once.

One history, worked out by hand, is cut into files in several ways. The books must not show how it was cut, in which
order the files came, or that two files word a row differently. May opens at 1000.00:

    08 May  SALARY  +3000.00    31 May  KOPI  -5.00 (twice)    03 June  GROCER  -90.00
    20 May  RENT    -1000.00                                   30 June  INTEREST  +10.00

June closes at 2910.00. Income 3010.00, spending 1100.00.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import permutations

import pytest
from httpx import AsyncClient

from tests.integration.test_an_entry_must_be_the_same_money import _manual_entry, _run_matching
from tests.integration.test_core_journeys_books import _approve_if_waiting, _flows
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_transfers_of_the_whole_book import _in_transit
from tests.integration.test_user_case_journeys import (
    _account,
    _approve,
    _balances,
    _bank_csv,
    _cash_sections,
    _get,
    _money,
    _upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-15")]

HISTORY = [
    ("2026-05-08", "SALARY", "", "3000.00"),
    ("2026-05-20", "RENT", "1000.00", ""),
    ("2026-05-31", "KOPI", "5.00", ""),
    ("2026-05-31", "KOPI", "5.00", ""),
    ("2026-06-03", "GROCER", "90.00", ""),
    ("2026-06-30", "INTEREST", "", "10.00"),
]
BOOKS = _money("3010.00", "1100.00", "1910.00")
CATEGORIES = {"SALARY": "SALARY", "RENT": "HOUSING", "KOPI": "DINING", "GROCER": "GROCERIES", "INTEREST": "INTEREST"}
CATEGORIES |= {f"{name} REF 7": category for name, category in CATEGORIES.items()}


def _file(start: str, end: str, first: int, last: int, *, worded: str = "") -> bytes:
    """The rows ``first`` to ``last`` of the history, with the balance before the first and after the last."""

    def after(rows: list) -> Decimal:
        return Decimal("1000.00") + sum(Decimal(into or 0) - Decimal(out or 0) for _, _, out, into in rows)

    rows = [(day, name + worded, out, into) for day, name, out, into in HISTORY[first:last]]
    return _bank_csv(start, end, f"{after(HISTORY[:first]):.2f}", f"{after(HISTORY[:last]):.2f}", rows)


MAY = _file("2026-05-01", "2026-05-31", 0, 4)
CUTS = {
    "both-list-the-last-day": [MAY, _file("2026-05-31", "2026-06-30", 2, 6, worded=" REF 7")],
    "the-first-was-saved-during-its-last-day": [
        _file("2026-05-01", "2026-05-31", 0, 3),
        _file("2026-05-31", "2026-06-30", 2, 6, worded=" REF 7"),
    ],
    "the-second-goes-on-during-that-day": [
        _file("2026-05-01", "2026-05-31", 0, 3),
        _file("2026-05-31", "2026-06-30", 3, 6, worded=" REF 7"),
    ],
    "a-month-and-the-quarter": [MAY, _file("2026-05-01", "2026-06-30", 0, 6, worded=" REF 7")],
    "the-same-month-twice": [
        MAY,
        _file("2026-05-01", "2026-05-31", 0, 4, worded=" REF 7"),
        _file("2026-06-01", "2026-06-30", 4, 6),
    ],
    "two-months-and-the-quarter": [
        MAY,
        _file("2026-06-01", "2026-06-30", 4, 6),
        _file("2026-05-01", "2026-06-30", 0, 6, worded=" REF 7"),
    ],
    "from-the-middle-of-may": [MAY, _file("2026-05-15", "2026-06-30", 1, 6, worded=" REF 7")],
}
SHARED_DAY = CUTS["both-list-the-last-day"]


async def _confirm_and_approve(client: AsyncClient, statement: str) -> None:
    """The person confirms that the two equal rows of 31 May are two, and approves."""
    if (await _get(client, f"/statements/{statement}/review"))["status"] != "approved":
        confirmed = await client.post(f"/statements/{statement}/conflict-resolutions", json={})
        assert confirmed.status_code == 200, confirmed.text
    await _approve_if_waiting(client, statement)


async def _post(client: AsyncClient, filename: str, content: bytes, bank: str, account: str) -> str:
    statement = await _upload(client, filename, content, bank, account_id=account)
    await _confirm_and_approve(client, statement)
    return statement


async def _upload_all(client: AsyncClient, files: list[bytes]) -> list[str]:
    account = await _account(client, "DBS Savings", "ASSET")
    return [await _post(client, f"{number}.csv", content, "DBS", account) for number, content in enumerate(files)]


async def _assert_the_history_is_booked_once(client: AsyncClient) -> None:
    assert await _flows(client) == BOOKS
    balances = await _balances(client)
    assert balances["DBS Savings"] == Decimal("2910.00")
    # Nothing is left unexplained, and the day in the middle is right too.
    assert balances.get("Unexplained Statement Gap Equity", Decimal("0")) == Decimal("0")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-05-31")
    assert Decimal(sheet["total_assets"]) == Decimal("2990.00")
    assert await _cash_sections(client, "2026-05-01", "2026-06-30") == _money("1910.00", "0.00", "0.00")
    [coverage] = (await _get(client, "/statements/coverage?as_of=2026-06-30"))["items"]
    assert coverage["issues"] == [] and Decimal(coverage["latest_confirmed_balance"]) == Decimal("2910.00")


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
@pytest.mark.parametrize("cut", CUTS)
async def test_the_books_do_not_show_how_the_history_was_cut(
    client: AsyncClient, model_names_rows, cut: str, backwards: bool
) -> None:
    model_names_rows(CATEGORIES)

    await _upload_all(client, CUTS[cut][:: -1 if backwards else 1])

    await _assert_the_history_is_booked_once(client)


async def test_rows_that_auto_fill_took_are_booked_once_too(client: AsyncClient, model_places_nothing) -> None:
    await _upload_all(client, SHARED_DAY)

    await _assert_the_history_is_booked_once(client)


@pytest.mark.parametrize("removed", [(0, 1), (1, 0)], ids=["the-first-goes", "the-second-goes"])
async def test_a_removed_statement_takes_only_what_no_other_one_lists(
    client: AsyncClient, model_names_rows, removed: tuple[int, int]
) -> None:
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, SHARED_DAY)
    left = {0: _money("3000.00", "1010.00", "1990.00"), 1: _money("10.00", "100.00", "-90.00")}

    assert (await client.delete(f"/statements/{statements[removed[0]]}")).status_code == 204
    assert await _flows(client) == left[removed[1]]
    assert (await _balances(client))["DBS Savings"] == Decimal("2990.00" if removed[1] == 0 else "2910.00")

    assert (await client.delete(f"/statements/{statements[removed[1]]}")).status_code == 204
    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("0")


async def _row(client: AsyncClient, statement: str, description: str) -> dict:
    rows = (await _get(client, f"/statements/{statement}/review"))["transactions"]
    return next(row for row in rows if row["description"] == description)


async def _spent_on(client: AsyncClient) -> dict[str, Decimal]:
    report = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31")
    return {line["name"]: Decimal(line["amount"]) for line in report["expenses"] if Decimal(line["amount"])}


@pytest.mark.parametrize("corrected", [0, 1], ids=["on-the-first", "on-the-second"])
async def test_the_category_that_a_person_gives_counts_on_either_statement(
    client: AsyncClient, model_names_rows, corrected: int
) -> None:
    """The rent is on the statement of May and on the one from the middle of May."""
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, CUTS["from-the-middle-of-may"])
    row = await _row(client, statements[corrected], ["RENT", "RENT REF 7"][corrected])
    before = await _spent_on(client)

    answer = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "TRAVEL"}
    )

    assert answer.status_code == 201, answer.text
    after = await _spent_on(client)
    [moved_to] = after.keys() - before.keys()
    assert after[moved_to] == Decimal("1000.00") and sum(after.values()) == Decimal("1100.00")
    await _assert_the_history_is_booked_once(client)


async def _void(client: AsyncClient, memo: str) -> None:
    entries = (await _get(client, "/journal-entries?limit=100"))["items"]
    [entry] = [entry for entry in entries if entry["memo"] == memo and entry["status"] != "void"]
    voided = await client.post(f"/journal-entries/{entry['id']}/voidings", json={"reason": "Not right"})
    assert voided.status_code == 200, voided.text


@pytest.mark.parametrize("before_the_second", [True, False], ids=["before-the-second", "after-it"])
async def test_an_event_that_a_person_voided_does_not_come_back_with_another_statement(
    client: AsyncClient, model_names_rows, before_the_second: bool
) -> None:
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    may, later = CUTS["from-the-middle-of-may"]
    await _post(client, "may.csv", may, "DBS", account)

    if before_the_second:
        await _void(client, "RENT")
    await _post(client, "later.csv", later, "DBS", account)
    if not before_the_second:
        await _void(client, "RENT")

    assert await _flows(client) == _money("3010.00", "100.00", "2910.00")


async def test_voiding_the_entry_that_the_books_took_back_changes_nothing(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    await _upload_all(client, CUTS["from-the-middle-of-may"])

    await _void(client, "RENT REF 7")

    await _assert_the_history_is_booked_once(client)


async def test_a_person_can_say_that_two_rows_are_two_events(client: AsyncClient, model_names_rows) -> None:
    model_names_rows(CATEGORIES)
    await _upload_all(client, CUTS["from-the-middle-of-may"])

    await _void(client, "On another statement too: RENT REF 7")
    await _post(
        client,
        "july.csv",
        _bank_csv("2026-07-01", "2026-07-31", "2910.00", "2900.00", [("2026-07-04", "KOPI", "10.00", "")]),
        "DBS",
        await _account_id(client, "DBS Savings"),
    )

    assert await _flows(client) == _money("3010.00", "2110.00", "900.00")


async def _account_id(client: AsyncClient, name: str) -> str:
    return next(item["id"] for item in (await _get(client, "/accounts"))["items"] if item["name"] == name)


@pytest.mark.parametrize("order", permutations(("may", "june", "ocbc")), ids="-".join)
async def test_a_transfer_on_two_statements_of_the_sender_is_one_transfer(
    client: AsyncClient, model_names_rows, order: tuple[str, ...]
) -> None:
    """500.00 leaves DBS on 31 May, on both of its statements, and reaches OCBC on 1 June."""
    model_names_rows({"TO OCBC": "TRANSFER", "FAST TO OCBC": "TRANSFER", "FROM DBS": "OTHER_INCOME"})
    dbs, ocbc = await _account(client, "DBS Savings", "ASSET"), await _account(client, "OCBC Savings", "ASSET")
    sent = ("2026-05-31", "TO OCBC", "500.00", "")
    files = {
        "may": (_bank_csv("2026-05-01", "2026-05-31", "1000.00", "500.00", [sent]), "DBS", dbs),
        "june": (
            _bank_csv("2026-05-31", "2026-06-30", "1000.00", "500.00", [("2026-05-31", "FAST TO OCBC", "500.00", "")]),
            "DBS",
            dbs,
        ),
        "ocbc": (
            _bank_csv("2026-05-01", "2026-06-30", "200.00", "700.00", [("2026-06-01", "FROM DBS", "", "500.00")]),
            "OCBC",
            ocbc,
        ),
    }
    for name in order:
        content, bank, account = files[name]
        await _post(client, f"{name}.csv", content, bank, account)

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("500.00"), Decimal("700.00"))
    assert await _in_transit(client) == Decimal("0.00")


async def test_a_card_payment_on_two_statements_of_the_bank_is_paid_once(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"CARD PAYMENT": "CARD_REPAYMENT", "CITI CARD": "CARD_REPAYMENT", "THANK YOU": "CARD_REPAYMENT"})
    dbs, card = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Citi Card", "LIABILITY")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "955.00", [("2026-05-31", "CARD PAYMENT", "45.00", "")])
    june = _bank_csv("2026-05-31", "2026-06-30", "1000.00", "955.00", [("2026-05-31", "CITI CARD", "45.00", "")])
    bill = _bank_csv("2026-05-10", "2026-06-09", "45.00", "0.00", [("2026-06-01", "THANK YOU", "", "45.00")])

    for name, content, bank, account in (
        ("may", may, "DBS", dbs),
        ("card", bill, "Citi", card),
        ("june", june, "DBS", dbs),
    ):
        await _post(client, f"{name}.csv", content, bank, account)

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("955.00"), Decimal("0.00"))
    assert await _in_transit(client) == Decimal("0.00")
    assert await _cash_sections(client, "2026-05-01", "2026-06-30") == _money("0.00", "0.00", "-45.00")


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
async def test_two_bills_of_a_card_that_list_the_same_day_owe_it_once(
    client: AsyncClient, model_names_rows, backwards: bool
) -> None:
    """A bill prints what is owed, so a purchase raises its balance."""
    model_names_rows(CATEGORIES)
    card = await _account(client, "Citi Card", "LIABILITY")
    may = _bank_csv("2026-05-01", "2026-05-31", "100.00", "130.00", [("2026-05-31", "KOPI", "30.00", "")])
    june = [("2026-05-31", "KOPI REF 7", "30.00", ""), ("2026-06-03", "GROCER", "90.00", "")]
    bills = [may, _bank_csv("2026-05-31", "2026-06-30", "100.00", "220.00", june)]

    for number, bill in enumerate(bills[:: -1 if backwards else 1]):
        await _post(client, f"{number}.csv", bill, "Citi", card)

    assert await _flows(client) == _money("0.00", "120.00", "-120.00")
    balances = await _balances(client)
    assert balances["Citi Card"] == Decimal("220.00")
    assert balances.get("Unexplained Statement Gap Equity", Decimal("0")) == Decimal("0")


async def test_a_row_that_was_typed_in_by_hand_is_on_neither_statement_twice(
    client: AsyncClient, model_names_rows
) -> None:
    """The first statement finds the entry of the person. The second lists the same row, in other words."""
    model_names_rows({"RENT": "HOUSING", "GIRO LANDLORD": "HOUSING"})
    dbs, rent = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Rent", "EXPENSE")
    books = {"dbs": dbs, "rent": rent}
    await _manual_entry(client, books, [("DEBIT", "rent", "100.00"), ("CREDIT", "dbs", "100.00")], memo="RENT")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "900.00", [("2026-05-08", "RENT", "100.00", "")])
    await _post(client, "may.csv", may, "DBS", dbs)

    again = _bank_csv("2026-05-01", "2026-06-30", "1000.00", "900.00", [("2026-05-08", "GIRO LANDLORD", "100.00", "")])
    await _post(client, "again.csv", again, "DBS", dbs)

    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")


async def test_a_row_that_matching_found_on_the_other_statement_is_booked_once(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    may, later = CUTS["from-the-middle-of-may"]
    await _post(client, "may.csv", may, "DBS", account)
    second = await _upload(client, "later.csv", later, "DBS", account_id=account)
    await _run_matching(client)

    await _confirm_and_approve(client, second)

    await _assert_the_history_is_booked_once(client)


async def test_statements_whose_balances_disagree_are_not_joined(client: AsyncClient, model_names_rows) -> None:
    """Equal days and amounts, another balance: a second account of the bank, or a file that is not whole."""
    model_names_rows({"RENT": "HOUSING", "RENT B": "HOUSING"})
    account = await _account(client, "DBS Savings", "ASSET")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "900.00", [("2026-05-08", "RENT", "100.00", "")])
    await _post(client, "may.csv", may, "DBS", account)
    other = _bank_csv("2026-05-01", "2026-05-31", "7000.00", "6900.00", [("2026-05-08", "RENT B", "100.00", "")])
    second = await _upload(client, "other.csv", other, "DBS", account_id=account)

    refused = await _approve(client, second)

    assert refused.status_code == 400 and "overlaps an approved statement" in refused.text
    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")
