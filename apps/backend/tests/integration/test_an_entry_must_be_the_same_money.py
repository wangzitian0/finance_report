"""A statement row is money moving on one account, one way, by one amount.

An entry is that money only when it moves the same account, the same way. An entry that moves money on several
accounts holds one row for each of them, and never two for one. Every expected result below is worked out by hand from
the entry and the rows that the test sends in.
"""

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_user_case_journeys import _account, _approve, _balances, _bank_csv, _get, _upload

pytestmark = pytest.mark.integration

MEMO = "LANDLORD PTE LTD"


async def _books(client: AsyncClient) -> dict[str, str]:
    return {
        name: await _account(client, label, kind)
        for name, label, kind in [
            ("dbs", "DBS Savings", "ASSET"),
            ("ocbc", "OCBC Savings", "ASSET"),
            ("card", "Citi Card", "LIABILITY"),
            ("amex", "Amex Card", "LIABILITY"),
            ("fees", "Bank Fees", "EXPENSE"),
            ("rent", "Office Rent", "EXPENSE"),
            ("sales", "Sales", "INCOME"),
        ]
    }


async def _manual_entry(
    client: AsyncClient, books: dict[str, str], lines: list[tuple[str, str, str]], memo: str = MEMO
) -> str:
    draft = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-05-08",
            "memo": memo,
            "lines": [
                {"account_id": books[account], "direction": side, "amount": amount, "currency": "SGD"}
                for side, account, amount in lines
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text
    return draft.json()["id"]


async def _upload_one_row(client: AsyncClient, account: str | None, out: str, into: str) -> str:
    closing = str(Decimal("5000.00") - Decimal(out or "0") + Decimal(into or "0"))
    export = _bank_csv("2026-05-01", "2026-05-31", "5000.00", closing, [("2026-05-08", MEMO, out, into)])
    form = {"account_id": account} if account else {}
    return await _upload(client, "may.csv", export, "DBS", **form)


PAID_FROM_DBS = [("DEBIT", "rent", "1000.00"), ("CREDIT", "dbs", "1000.00")]
PAID_FROM_OCBC = [("DEBIT", "rent", "1000.00"), ("CREDIT", "ocbc", "1000.00")]


async def test_approval_alone_still_books_a_row_paid_from_another_account(client: AsyncClient) -> None:
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_OCBC, memo="May rent")
    statement = await _upload_one_row(client, books["dbs"], "1000.00", "")

    approved = await _approve(client, statement)

    assert approved.status_code == 200, approved.text
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("4000.00"), Decimal("-1000.00"))


async def test_a_payment_from_another_account_does_not_cover_a_row_of_an_account_the_approval_makes(
    client: AsyncClient,
) -> None:
    """The entry reads like the bank's line, but it left OCBC. The new account gets the row."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_OCBC)
    statement = await _upload_one_row(client, None, "1000.00", "")

    approved = await _approve(client, statement, create_account_if_missing=True)

    assert approved.status_code == 200, approved.text
    accounts = await _get(client, "/accounts?include_balance=true")
    [new_account] = [a for a in accounts["items"] if a["id"] == approved.json()["account_id"]]
    assert Decimal(new_account["balance"]) == Decimal("4000.00")  # what the statement closes on
    assert (await _balances(client))["OCBC Savings"] == Decimal("-1000.00")


async def test_a_voided_entry_that_was_typed_in_again_is_that_row(client: AsyncClient) -> None:
    """The person types an entry for a row of the books, voids it as wrong, and types the right one."""
    books = await _books(client)
    await _upload_one_row(client, books["dbs"], "1000.00", "")
    wrong = await _manual_entry(client, books, [("DEBIT", "fees", "1000.00"), ("CREDIT", "dbs", "1000.00")])
    voided = await client.post(f"/journal-entries/{wrong}/voidings", json={"reason": "It was rent"})
    assert voided.status_code == 200, voided.text

    await _manual_entry(client, books, PAID_FROM_DBS)

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Office Rent"], balances["Bank Fees"]) == (
        Decimal("4000.00"),
        Decimal("1000.00"),
        Decimal("0"),
    )
    assert balances["Expense - To Confirm"] == Decimal("0")
