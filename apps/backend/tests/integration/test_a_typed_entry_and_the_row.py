"""An entry that a person typed and a row of a file are one payment only when they move the same money.

Every expected result below is worked out by hand from the entry and the rows that the test sends in.
"""

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _upload

pytestmark = pytest.mark.integration

MEMO = "LANDLORD PTE LTD"
Lines = list[tuple[str, str, str]]

PAID_FROM_DBS = [("DEBIT", "rent", "1000.00"), ("CREDIT", "dbs", "1000.00")]
PAID_FROM_OCBC = [("DEBIT", "rent", "1000.00"), ("CREDIT", "ocbc", "1000.00")]
CARD_REPAID = [("DEBIT", "card", "1000.00"), ("CREDIT", "dbs", "1000.00")]
CARD_PURCHASE = [("DEBIT", "rent", "1000.00"), ("CREDIT", "card", "1000.00")]


async def _books(client: AsyncClient) -> dict[str, str]:
    return {
        name: await _account(client, label, kind)
        for name, label, kind in [
            ("dbs", "DBS Savings", "ASSET"),
            ("ocbc", "OCBC Savings", "ASSET"),
            ("card", "Citi Card", "LIABILITY"),
            ("amex", "Amex Card", "LIABILITY"),
            ("rent", "Office Rent", "EXPENSE"),
            ("sales", "Sales", "INCOME"),
        ]
    }


async def _type(client: AsyncClient, books: dict[str, str], lines: Lines, **tags: str) -> None:
    draft = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-05-08",
            "memo": MEMO,
            "lines": [
                {"account_id": books[account], "direction": side, "amount": amount, "currency": "SGD"}
                | ({"tags": {"economic_category": tags[account]}} if account in tags else {})
                for side, account, amount in lines
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text


async def _statement(
    client: AsyncClient,
    account: str | None,
    opening: str,
    closing: str,
    rows: list[tuple[str, str, str, str]],
    bank: str = "DBS",
    name: str = "may.csv",
) -> str:
    content = _bank_csv("2026-05-01", "2026-05-31", opening, closing, rows)
    return await _upload(client, name, content, bank, **({"account_id": account} if account else {}))


async def _one_row(client: AsyncClient, account: str | None, out: str, into: str) -> str:
    closing = str(Decimal("5000.00") - Decimal(out or "0") + Decimal(into or "0"))
    return await _statement(client, account, "5000.00", closing, [("2026-05-08", MEMO, out, into)])


async def _live_entries(client: AsyncClient) -> int:
    entries = (await _get(client, "/journal-entries"))["items"]
    return sum(entry["status"] != "void" for entry in entries)


async def _row_entries(client: AsyncClient) -> int:
    """The entries of the rows that have the text of the typed entry. The typed entry itself is a manual one."""
    entries = (await _get(client, "/journal-entries"))["items"]
    return sum(entry["memo"] == MEMO and entry["source_type"] == "book" for entry in entries)


@pytest.mark.parametrize(
    "entry,statement_account,out,into,is_the_same_money",
    [
        pytest.param(PAID_FROM_DBS, "dbs", "1000.00", "", True, id="paid from the account"),
        pytest.param(PAID_FROM_DBS, "dbs", "", "1000.00", False, id="row comes in, entry paid out"),
        pytest.param(PAID_FROM_OCBC, "dbs", "1000.00", "", False, id="entry paid from another account"),
        pytest.param(CARD_REPAID, "card", "", "1000.00", True, id="card statement shows the repayment"),
        pytest.param(CARD_REPAID, "card", "1000.00", "", False, id="card purchase is not the repayment"),
        pytest.param(CARD_PURCHASE, "card", "1000.00", "", True, id="card statement shows the purchase"),
        pytest.param(CARD_PURCHASE, "card", "", "1000.00", False, id="card refund is not the purchase"),
        pytest.param(PAID_FROM_DBS, None, "1000.00", "", True, id="file without an account, same way"),
        pytest.param(PAID_FROM_DBS, None, "", "1000.00", False, id="file without an account, opposite way"),
    ],
)
async def test_a_typed_entry_is_a_row_only_on_the_same_account_the_same_way(
    client: AsyncClient,
    entry: Lines,
    statement_account: str | None,
    out: str,
    into: str,
    is_the_same_money: bool,
) -> None:
    books = await _books(client)
    # DBS is cash by its name, so the cash flow needs the other side: the person says that the card is a card.
    await client.put(f"/accounts/{books['card']}", json={"nature": "credit_card"})
    await _type(client, books, entry)

    await _one_row(client, books[statement_account] if statement_account else None, out, into)

    assert await _row_entries(client) == (0 if is_the_same_money else 1)


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 100.00; unclassified cash 100.00, discrepancy 0.00)",
    reason="The cash-flow statement cannot yet split one expense paid partly in cash and partly on a card",
)
async def test_only_the_part_on_the_account_counts(client: AsyncClient) -> None:
    """1000.00 of rent, 900.00 from the bank and 100.00 on the card, is not a bank payment of 1000.00."""
    books = await _books(client)
    await _type(
        client, books, [("DEBIT", "rent", "1000.00"), ("CREDIT", "dbs", "900.00"), ("CREDIT", "card", "100.00")]
    )

    await _one_row(client, books["dbs"], "1000.00", "")

    # Both count. The bank printed 4000.00, and the account holds what the bank printed.
    balances = await _balances(client)
    assert (balances["Office Rent"], balances["Expense - To Confirm"]) == (Decimal("1000.00"), Decimal("1000.00"))
    assert balances["DBS Savings"] == Decimal("4000.00")


async def test_money_out_and_money_in_do_not_add_up_to_a_payment(client: AsyncClient) -> None:
    books = await _books(client)
    await _type(client, books, [("DEBIT", "rent", "600.00"), ("CREDIT", "dbs", "600.00")])
    await _type(client, books, [("DEBIT", "dbs", "400.00"), ("CREDIT", "sales", "400.00")])

    await _one_row(client, books["dbs"], "1000.00", "")

    assert await _row_entries(client) == 1


@pytest.mark.parametrize("receiving_first", [False, True], ids=["paying-file-first", "receiving-file-first"])
async def test_a_typed_transfer_is_the_row_of_both_accounts(client: AsyncClient, receiving_first: bool) -> None:
    books = await _books(client)
    await _type(client, books, [("DEBIT", "ocbc", "1000.00"), ("CREDIT", "dbs", "1000.00")])
    files = [("dbs", "DBS", "5000.00", "4000.00", "1000.00", ""), ("ocbc", "OCBC", "0.00", "1000.00", "", "1000.00")]

    for name, bank, opening, closing, out, into in sorted(files, reverse=receiving_first):
        rows = [("2026-05-08", MEMO, out, into)]
        await _statement(client, books[name], opening, closing, rows, bank, f"{name}.csv")

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("4000.00"), Decimal("1000.00"))
    assert await _live_entries(client) == 2  # the opening of the paying account, and the transfer once


async def test_a_typed_split_holds_the_rows_of_two_cards(client: AsyncClient) -> None:
    """3000.00 from the bank repays 2000.00 on one card and 1000.00 on another, and all three files show it."""
    books = await _books(client)
    split = [("DEBIT", "card", "2000.00"), ("DEBIT", "amex", "1000.00"), ("CREDIT", "dbs", "3000.00")]
    await _type(client, books, split, card="CARD_REPAYMENT", amex="CARD_REPAYMENT")

    await _statement(client, books["dbs"], "5000.00", "2000.00", [("2026-05-08", "CARD PAYMENTS", "3000.00", "")])
    for card, amount in (("card", "2000.00"), ("amex", "1000.00")):
        rows = [("2026-05-09", "THANK YOU", "", amount)]
        await _statement(client, books[card], "0.00", amount, rows, card, f"{card}.csv")

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"], balances["Amex Card"]) == (
        Decimal("2000.00"),
        Decimal("-2000.00"),
        Decimal("-1000.00"),
    )
    assert await _live_entries(client) == 2


async def test_a_payment_typed_after_its_row_was_booked_takes_the_place_of_the_row(client: AsyncClient) -> None:
    books = await _books(client)
    await _one_row(client, books["dbs"], "1000.00", "")

    await _type(client, books, PAID_FROM_DBS)

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Office Rent"]) == (Decimal("4000.00"), Decimal("1000.00"))
    assert await _live_entries(client) == 2


async def test_a_row_that_a_second_file_words_differently_is_booked_once(client: AsyncClient) -> None:
    books = await _books(client)
    await _statement(client, books["dbs"], "1000.00", "950.00", [("2026-05-25", "NTUC FAIRPRICE", "50.00", "")])

    again = _bank_csv(
        "2026-05-20", "2026-06-30", "1000.00", "950.00", [("2026-05-25", "NTUC FAIRPRICE #12", "50.00", "")]
    )
    await _upload(client, "june.csv", again, "DBS", account_id=books["dbs"])

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Expense - To Confirm"]) == (Decimal("950.00"), Decimal("50.00"))


async def test_a_file_that_starts_on_the_day_the_last_one_ends_is_filled(client: AsyncClient) -> None:
    """Banks print the boundary day on both statements. No row is shared, so June is booked."""
    books = await _books(client)
    await _statement(client, books["dbs"], "1000.00", "950.00", [("2026-05-08", "NTUC", "50.00", "")])

    june = _bank_csv("2026-05-31", "2026-06-30", "950.00", "920.00", [("2026-06-10", "BOOKSHOP", "30.00", "")])
    await _upload(client, "june.csv", june, "DBS", account_id=books["dbs"])

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Expense - To Confirm"]) == (Decimal("920.00"), Decimal("80.00"))
    assert await _live_entries(client) == 3  # the opening and one entry for each row: no unexplained money


async def test_a_card_bill_keeps_its_receipt_when_the_bank_file_is_removed(client: AsyncClient) -> None:
    """The bill lists 500.00 that came in, whether or not the bank statement that paid it is still there."""
    books = await _books(client)
    paid = [("2026-05-31", "CARD PAYMENT", "500.00", "")]
    bank = await _statement(client, books["dbs"], "1000.00", "500.00", paid)
    received = [("2026-05-31", "CARD PAYMENT", "", "500.00")]
    await _statement(client, books["card"], "700.00", "200.00", received, "Citi", "card.csv")
    assert (await _balances(client))["Citi Card"] == Decimal("200.00")

    removed = await client.delete(f"/statements/{bank}")

    assert removed.status_code == 204, removed.text
    assert (await _balances(client))["Citi Card"] == Decimal("200.00")


@pytest.mark.uc("UC-24")
async def test_a_payroll_split_typed_by_hand_is_the_salary_row_of_the_bank(client: AsyncClient) -> None:
    """5500.00 gross: 500.00 goes to tax, 1000.00 to the retirement fund, and the bank receives 4000.00."""
    books = {
        name: await _account(client, label, kind)
        for name, label, kind in [
            ("dbs", "DBS Savings", "ASSET"),
            ("cpf", "Retirement Fund", "ASSET"),
            ("tax", "Income Tax Paid", "EXPENSE"),
            ("pay", "Gross Salary", "INCOME"),
        ]
    }
    # The fund is not money that can be spent, so the cash-flow statement does not count it as cash.
    fund = await client.put(f"/accounts/{books['cpf']}", json={"nature": "retirement_and_insurance"})
    assert fund.status_code == 200, fund.text
    split = [("DEBIT", "dbs", "4000.00"), ("DEBIT", "cpf", "1000.00"), ("DEBIT", "tax", "500.00")]
    await _type(client, books, [*split, ("CREDIT", "pay", "5500.00")])

    await _statement(client, books["dbs"], "1000.00", "5000.00", [("2026-05-08", "ACME PAYROLL", "", "4000.00")])

    balances = await _balances(client)
    assert (balances["Gross Salary"], balances["Income Tax Paid"]) == (Decimal("5500.00"), Decimal("500.00"))
    assert (balances["DBS Savings"], balances["Retirement Fund"]) == (Decimal("5000.00"), Decimal("1000.00"))
    # The row is the net salary that the entry already holds, so no second entry books it.
    assert [entry["memo"] for entry in (await _get(client, "/journal-entries"))["items"]].count("ACME PAYROLL") == 0


@pytest.mark.uc("UC-31")
async def test_a_difference_of_a_few_cents_is_written_off_by_hand(client: AsyncClient) -> None:
    """April closes on 4000.00 and May opens on 3999.98. A typed entry says that the two cents were spent."""
    books = await _books(client)
    books["rounding"] = await _account(client, "Rounding Differences", "EXPENSE")
    april = [("2026-04-08", "GROCER", "1000.00", "")]
    content = _bank_csv("2026-04-01", "2026-04-30", "5000.00", "4000.00", april)
    await _upload(client, "april.csv", content, "DBS", account_id=books["dbs"])
    await _statement(client, books["dbs"], "3999.98", "2999.98", [("2026-05-08", MEMO, "1000.00", "")])

    async def unexplained() -> int:
        entries = (await _get(client, "/journal-entries"))["items"]
        return sum(e["memo"] == "Balance that no statement row explains" and e["status"] != "void" for e in entries)

    assert await unexplained() == 1
    await _type(client, books, [("DEBIT", "rounding", "0.02"), ("CREDIT", "dbs", "0.02")])

    assert (await unexplained(), await _row_entries(client)) == (0, 1)
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Rounding Differences"]) == (Decimal("2999.98"), Decimal("0.02"))
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-05-31&currency=SGD")
    assert sheet["is_balanced"] is True and Decimal(sheet["total_assets"]) == Decimal("2999.98")
    result = await _get(client, "/reports/income-statement?start_date=2026-05-01&end_date=2026-05-31&currency=SGD")
    assert Decimal(result["total_expenses"]) == Decimal("1000.02")
    assert "Rounding Differences" in [line["name"] for line in result["expenses"]]
