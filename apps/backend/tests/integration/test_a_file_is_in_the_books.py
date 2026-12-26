"""A file is in the books when it is read: upload, then the reports. Nothing is pressed."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import fitz
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction import BankStatementStatus, wait_for_parse_tasks
from src.extraction.orm.statement_summary import StatementSummary
from src.llm import ModelCallFailed, ModelFailureKind
from src.old_books import convert_old_books
from src.pricing.orm.market_data import FxRate
from tests._support.fake_llm import install_fake_model
from tests.integration.test_broker_holdings import MARCH, _holding
from tests.integration.test_broker_holdings import _file as _broker_file
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

UNEXPLAINED = "Unexplained on statements"


def _row(day: str, text: str, amount: str, direction: str, currency: str = "SGD") -> dict[str, Any]:
    return {"date": day, "description": text, "amount": amount, "direction": direction, "currency": currency}


def _file(rows: list[dict], **printed: Any) -> dict[str, Any]:
    """A March bank statement as the model reads it: by default it prints 1000.00 and 1400.00."""
    return {
        "institution": "DBS",
        "account_last4": "4417",
        "currency": "SGD",
        "period_start": "2026-03-01",
        "period_end": "2026-03-31",
        "opening_balance": "1000.00",
        "closing_balance": "1400.00",
        "transactions": rows,
        **printed,
    }


PAY = _row("2026-03-05", "PAY ACME", "500.00", "IN")
SHOP = _row("2026-03-09", "GROCER", "100.00", "OUT")
MISREAD = _row("2026-03-09", "GROCER", "1100.00", "OUT")


@pytest.fixture
def upload(client: AsyncClient, monkeypatch, model_names_rows):
    """Upload one PDF that the stand-in model reads as ``payload``; ``send.reads`` changes what it reads next."""
    model_names_rows({"PAY ACME": "SALARY", "GROCER": "GROCERIES", "CASH DIVIDEND": "INVESTMENT_INCOME"})
    shown: dict[str, Any] = {}
    refuse: list[str] = []
    second: dict[str, Any] = {}

    def reply(content) -> str:
        text = content if isinstance(content, str) else " ".join(part for part in content if isinstance(part, str))
        if any(marker in text for marker in refuse):
            raise ModelCallFailed(ModelFailureKind.REJECTED, "the stand-in refuses")
        if second and "Look for a missing row" in text:  # The model is told of a failed check and reads again.
            return json.dumps(second)
        if "TRANSACTION ROWS EXTRACTION" in text:
            return json.dumps({**shown, "opening_balance": None, "closing_balance": None})
        if "HEADER & BALANCES CHECK ONLY" in text:
            return json.dumps({**shown, "transactions": []})
        return json.dumps(shown)

    sent = install_fake_model(monkeypatch, reply)

    def reads(payload: dict[str, Any] | None) -> None:
        refuse[:] = [""] if payload is None else []
        if payload is not None:
            shown.clear()
            shown.update(payload)

    async def send(payload: dict[str, Any], **form: str) -> str:
        shown.clear()
        shown.update(payload)
        with fitz.open() as document:
            document.new_page().insert_text((72, 72), f"Statement {json.dumps(payload)[:2000]}")
            content = document.tobytes()
        response = await client.post(
            "/statements",
            files={"file": ("march.pdf", content, "application/pdf")},
            data={"institution": payload["institution"], **form},
        )
        assert response.status_code == 202, response.text
        await wait_for_parse_tasks()
        return response.json()["id"]

    send.reads = reads
    send.reads_again = second.update
    send.refuse = refuse
    send.sent = sent
    return send


async def _page(client: AsyncClient, statement: str) -> tuple[str, str]:
    """The status of a file and what its page says about it."""
    detail = await _get(client, f"/statements/{statement}")
    return detail["status"], detail["validation_error"] or ""


async def _lines(client: AsyncClient) -> dict[str, str]:
    """The lines of the income statement of the year."""
    report = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31&currency=SGD")
    return {line["name"]: line["amount"] for line in report["income"] + report["expenses"]}


async def _assets(client: AsyncClient) -> str:
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31&currency=SGD")
    assert sheet["is_balanced"], sheet
    return sheet["total_assets"]


async def _type_a_line(client: AsyncClient, bank: str, amount: str) -> str:
    """The person types that groceries were paid from the bank."""
    groceries = await _account(client, "Typed Groceries", "EXPENSE")
    lines = [
        {"account_id": account, "direction": side, "amount": amount, "currency": "SGD"}
        for account, side in ((groceries, "DEBIT"), (bank, "CREDIT"))
    ]
    entry = await client.post("/journal-entries", json={"entry_date": "2026-03-10", "memo": "Shop", "lines": lines})
    assert entry.status_code == 201, entry.text
    posted = await client.post(f"/journal-entries/{entry.json()['id']}/postings")
    assert posted.status_code == 200, posted.text
    return entry.json()["id"]


async def test_a_misread_row_shows_in_the_income_statement_and_the_printed_balance_holds(client, upload):
    statement = await upload(_file([PAY, MISREAD]))

    status, says = await _page(client, statement)
    assert status == "approved"
    assert "lead to 400.00, but it prints 1400.00" in says and UNEXPLAINED in says
    assert await _lines(client) == {
        "Income - Salary": "500.00",
        "Expense - Groceries": "1100.00",
        UNEXPLAINED: "-1000.00",
    }
    assert await _assets(client) == "1400.00"


async def test_a_second_look_that_the_provider_refuses_leaves_the_first_reading(client, upload):
    """The rows do not reach the printed balance, so the page is asked about once more. That is refused."""
    upload.refuse.append("HIGH-RESOLUTION TARGETED PAGE")
    statement = await upload(_file([{**PAY, "page": 1}, {**MISREAD, "page": 1}]))

    assert any("HIGH-RESOLUTION TARGETED PAGE" in str(content) for content in upload.sent)
    assert (await _page(client, statement))[0] == "approved"
    assert await _assets(client) == "1400.00"


@pytest.mark.parametrize("typed_first", [True, False], ids=["typed-first", "file-first"])
async def test_a_typed_line_stands_for_the_misread_row_until_it_is_voided(client, upload, typed_first):
    bank = await _account(client, "DBS Savings", "ASSET")
    if typed_first:
        entry = await _type_a_line(client, bank, "100.00")
    await upload(_file([PAY, MISREAD]), account_id=bank)
    if not typed_first:
        entry = await _type_a_line(client, bank, "100.00")

    assert await _lines(client) == {"Income - Salary": "500.00", "Typed Groceries": "100.00"}
    assert await _assets(client) == "1400.00"

    voided = await client.post(f"/journal-entries/{entry}/voidings", json={"reason": "Wrong"})
    assert voided.status_code == 200, voided.text
    assert (await _lines(client))["Expense - Groceries"] == "1100.00"
    assert await _assets(client) == "1400.00"


async def test_a_typed_line_of_another_amount_stays_beside_the_row(client, upload):
    bank = await _account(client, "DBS Savings", "ASSET")
    await upload(_file([PAY, SHOP]), account_id=bank)
    await _type_a_line(client, bank, "60.00")

    lines = await _lines(client)
    assert (lines["Expense - Groceries"], lines["Typed Groceries"]) == ("100.00", "60.00")


async def test_a_file_without_balances_counts_its_rows(client) -> None:
    bank = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-03-05", "PAY ACME", "", "500.00"), ("2026-03-09", "GROCER", "100.00", "")]
    content = _bank_csv("2026-03-01", "2026-03-31", "", "", rows)
    statement = await _upload(client, "march.csv", content, "DBS", account_id=bank)

    status, says = await _page(client, statement)
    assert status == "approved"
    assert "prints no opening and closing balance" in says
    assert (await _balances(client))["DBS Savings"] == Decimal("400.00")


async def test_a_currency_without_a_closing_counts_its_rows_and_the_other_keeps_its_balance(client, db, upload):
    db.add(
        FxRate(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 3, 1),
            source="test",
        )
    )
    await db.commit()
    rows = [PAY, SHOP, _row("2026-03-12", "PAY ACME", "70.00", "IN", "USD")]
    balances = [
        {"currency": "SGD", "opening": "1000.00", "closing": "1400.00"},
        {"currency": "USD", "opening": "20.00", "closing": None},
    ]
    statement = await upload(_file(rows, opening_balance=None, closing_balance=None, balances=balances))

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert "USD" in says
    by_currency = {
        item["currency"]: item["balance"]
        for item in (await _get(client, "/accounts?include_balance=true"))["items"]
        if item["type"] == "ASSET"
    }
    assert by_currency == {"SGD": "1400.00", "USD": "70.00"}


# A bank may print the balance beside each row and no opening or closing balance of its own.
NO_OWN_BALANCE = {"opening_balance": None, "closing_balance": None}
WORKED_OUT = "worked out from the balance beside its rows"


def _beside(rows: list[dict], *balances: str | None) -> list[dict]:
    """The rows with the balance that the file prints beside each of them."""
    return [{**row, "balance_after": balance} for row, balance in zip(rows, balances, strict=True)]


# March from 1000.00: two rows on the last day.
TOPUP = _row("2026-03-09", "GROCER", "50.00", "OUT")
THREE = [PAY, SHOP, TOPUP]


@pytest.mark.parametrize("newest_first", [False, True], ids=["oldest-first", "newest-first"])
async def test_a_csv_with_a_balance_beside_each_row_opens_at_what_the_rows_say(client, upload, newest_first):
    lines = ["2026-03-05,PAY ACME,500.00,1500.00", "2026-03-09,GROCER,-100.00,1400.00"]
    lines.append("2026-03-09,GROCER,-50.00,1350.00")
    content = "\n".join(["Date,Description,Amount,Balance", *(lines[::-1] if newest_first else lines)])

    statement = await _upload(client, "march.csv", content.encode(), "Harbour Bank")

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert WORKED_OUT in says and "prints no opening" not in says
    assert "MISSING_BALANCES" not in (await _get(client, f"/statements/{statement}"))["issue_codes"]
    assert await _assets(client) == "1350.00"
    assert await _lines(client) == {"Income - Salary": "500.00", "Expense - Groceries": "150.00"}


@pytest.mark.parametrize(
    ("rows", "printed", "newest_first"),
    [
        (_beside(THREE, "1500.00", "1400.00", "1350.00"), {}, False),
        (_beside(THREE, "1500.00", None, "1350.00"), {}, False),
        (_beside(THREE, "1500.00", "1400.00", "1350.00"), {}, True),
        # One balance for a day, beside its first row in the list.
        (_beside(THREE, "1500.00", "1350.00", None), {}, False),
        (_beside(THREE, "1500.00", "1400.00", "1350.00"), {"closing_balance": "1350.00"}, False),
    ],
    ids=["every-row", "last-row-of-a-day", "newest-first", "first-row-of-a-day", "only-the-opening-is-missing"],
)
async def test_a_pdf_with_a_balance_beside_its_rows_opens_at_what_the_rows_say(
    client, upload, rows, printed, newest_first
):
    listed = rows[::-1] if newest_first else rows

    statement = await upload(_file(listed, **{**NO_OWN_BALANCE, **printed}))

    status, says = await _page(client, statement)
    assert status == "approved", says
    # One sentence and nothing else: the file leaves nothing open.
    assert says == f"An opening or closing balance that this file does not print is {WORKED_OUT}."
    detail = await _get(client, f"/statements/{statement}")
    # The balance comes from the rows that it would check, so it is no proof of them.
    assert detail["balance_validated"] is None
    assert detail["confidence_score"] <= 59
    assert await _assets(client) == "1350.00"
    assert await _lines(client) == {"Income - Salary": "500.00", "Expense - Groceries": "150.00"}


async def test_a_row_misread_beside_its_balance_shows_and_the_last_balance_holds(client, upload):
    rows = _beside([PAY, MISREAD, TOPUP], "1500.00", "1400.00", "1350.00")

    statement = await upload(_file(rows, **NO_OWN_BALANCE))

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert UNEXPLAINED in says and WORKED_OUT in says
    assert (await _get(client, f"/statements/{statement}"))["balance_validated"] is False
    assert (await _lines(client))[UNEXPLAINED] == "-1000.00"
    assert await _assets(client) == "1350.00"


@pytest.mark.known_invariant_gap(
    "no_posted_entry: the journey posted no entry, so no invariant was exercised",
    reason="The journey deletes its only file, so it ends with empty books",
)
async def test_two_currencies_with_balances_beside_their_rows_are_one_statement(client, db, upload):
    db.add(
        FxRate(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 3, 1),
            source="test",
        )
    )
    await db.commit()
    rows = [PAY, SHOP, _row("2026-03-12", "PAY ACME", "70.00", "IN", "USD")]
    rows = _beside([*rows, _row("2026-03-14", "GROCER", "5.00", "OUT", "USD")], "1500.00", "1400.00", "90.00", "85.00")

    rows[1]["currency"] = ""  # A row without a code is in the currency of the header.
    statement = await upload(_file(rows, **NO_OWN_BALANCE))

    assert [item["id"] for item in (await _get(client, "/statements"))["items"]] == [statement]
    status, says = await _page(client, statement)
    assert status == "approved", says
    assert "lead to" not in says
    by_currency = {
        item["currency"]: item["balance"]
        for item in (await _get(client, "/accounts?include_balance=true"))["items"]
        if item["type"] == "ASSET"
    }
    assert by_currency == {"SGD": "1400.00", "USD": "85.00"}
    assert await _assets(client) == "1514.75"  # 1400.00 SGD and 85.00 USD at 1.35

    assert (await client.delete(f"/statements/{statement}")).status_code == 204
    assert await _lines(client) == {}
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31&currency=SGD")
    assert [Decimal(sheet[f"total_{side}"]) for side in ("assets", "liabilities", "equity")] == [0, 0, 0]
    flow = await _get(client, "/reports/cash-flow?start_date=2026-01-01&end_date=2026-12-31&currency=SGD")
    assert Decimal(flow["summary"]["ending_cash"]) == 0


async def test_one_currency_with_balances_beside_its_rows_keeps_them_when_the_other_prints_only_a_closing(
    client, db, upload
):
    db.add(
        FxRate(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 3, 1),
            source="test",
        )
    )
    await db.commit()
    rows = [PAY, SHOP, _row("2026-03-12", "PAY ACME", "70.00", "IN", "USD")]

    await upload(_file(_beside(rows, None, None, "90.00"), opening_balance=None, closing_balance="1400.00"))

    by_currency = {
        item["currency"]: item["balance"]
        for item in (await _get(client, "/accounts?include_balance=true"))["items"]
        if item["type"] == "ASSET"
    }
    assert by_currency == {"SGD": "400.00", "USD": "90.00"}


# The bank sums its charges up below the table, and the model lists the figure as a row.
CHARGES = _row("2026-03-31", "CHARGES OF THE MONTH", "23.00", "OUT")
SUMMED_UP = [*_beside([PAY, SHOP], "1500.00", "1400.00"), CHARGES]


@pytest.mark.parametrize(
    ("rows", "closing", "groceries", "adds_up"),
    [
        (SUMMED_UP, "1400.00", "100.00", True),
        ([*SUMMED_UP[-2::-1], CHARGES], "1400.00", "100.00", True),
        # One balance for a day of two rows, and one of them misread: the steps break without the other row.
        (_beside([PAY, SHOP, {**TOPUP, "amount": "5000.00"}], "1500.00", None, "1350.00"), "1350.00", "5100.00", False),
    ],
    ids=["summed-up-below-the-table", "newest-first", "one-balance-a-day"],
)
async def test_a_line_without_a_balance_is_no_row_when_the_balances_are_complete_without_it(
    client, upload, request, rows, closing, groceries, adds_up
):
    statement = await upload(_file(rows, closing_balance=closing))

    status, says = await _page(client, statement)
    assert status == "approved", says
    lines = await _lines(client)
    assert (lines["Expense - Groceries"], UNEXPLAINED in lines) == (groceries, not adds_up)
    assert await _assets(client) == closing
    # One call for the header and one for the rows, and no check asks more. A newest-first PDF is asked again in
    # any case, because the chain check reads the rows in the order listed.
    if request.node.callspec.id == "summed-up-below-the-table":
        assert len(upload.sent) == 2


@pytest.mark.parametrize(
    ("period", "read", "booked"),
    [
        (("2026-03-01", "2026-03-31"), ["2026-03-05", "2024-03-09"], ["2026-03-05", "2026-03-09"]),
        # Across New Year: January belongs to the later year, December to the earlier one.
        (
            ("2025-12-15", "2026-01-14"),
            ["2025-12-20", "2025-01-03", "2026-12-22"],
            ["2025-12-20", "2025-12-22", "2026-01-03"],
        ),
        # A row of the last days before the period keeps its year, also on a statement of a whole year.
        (("2025-01-01", "2025-12-31"), ["2025-01-05", "2024-12-30"], ["2024-12-30", "2025-01-05"]),
        # No row is inside the period, so the period may be what was misread.
        (("2026-03-01", "2026-03-31"), ["2024-03-05", "2024-03-09"], ["2024-03-05", "2024-03-09"]),
    ],
    ids=["march", "new-year", "whole-year", "no-row-inside"],
)
async def test_a_row_read_with_another_year_is_booked_in_the_year_of_its_statement(
    client, upload, period, read, booked
):
    rows = [{**PAY, "date": read[0]}, *({**SHOP, "date": day, "description": f"GROCER {day[5:]}"} for day in read[1:])]
    closing = str(Decimal("1500.00") - 100 * (len(read) - 1))

    statement = await upload(_file(rows, period_start=period[0], period_end=period[1], closing_balance=closing))

    detail = await _get(client, f"/statements/{statement}")
    assert sorted(row["txn_date"] for row in detail["transactions"]) == booked
    # A date outside the period fails a check, and the file is then read again.
    assert (len(upload.sent) == 2) == (booked[-1] >= period[0])


@pytest.mark.parametrize(
    ("institution", "opening", "closing", "category", "owed"),
    [
        ("American Express", "-1200.00", "-100.00", "CARD_REPAYMENT", "100.00"),
        # Into a bank account the same answer stands: it is borrowed money.
        ("DBS", "1000.00", "2100.00", "LOAN_PRINCIPAL", "1200.00"),
    ],
    ids=["into-a-card", "into-a-bank-account"],
)
async def test_money_into_a_card_is_never_a_loan(
    client, upload, model_names_rows, institution, opening, closing, category, owed
):
    model_names_rows({"REPAYMENT RECEIVED": "LOAN_PRINCIPAL", "GROCER": "GROCERIES"})
    rows = [_row("2026-03-05", "REPAYMENT RECEIVED", "1200.00", "IN"), SHOP]

    statement = await upload(_file(rows, institution=institution, opening_balance=opening, closing_balance=closing))

    listed = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    assert {row["text"]: row["category"] for row in listed}["REPAYMENT RECEIVED"] == category
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31&currency=SGD")
    assert sheet["is_balanced"], sheet
    assert sheet["total_liabilities"] == owed


@pytest.mark.parametrize("closing", [None, "200.00"], ids=["prints-no-balance", "prints-what-is-owed-at-the-end"])
async def test_a_card_whose_balance_beside_its_rows_is_what_is_owed_is_a_liability(client, upload, closing):
    repaid = _row("2026-03-12", "PAYMENT RECEIVED", "150.00", "IN")
    rows = _beside([SHOP, repaid, {**TOPUP, "date": "2026-03-15"}], "300.00", "150.00", "200.00")

    statement = await upload(
        _file(rows, institution="American Express", **{**NO_OWN_BALANCE, "closing_balance": closing})
    )

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert WORKED_OUT in says and "lead to" not in says
    # The running balances agree with the rows, and they are all that the score is made of.
    assert (await _get(client, f"/statements/{statement}"))["confidence_score"] == 35
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31&currency=SGD")
    assert sheet["is_balanced"], sheet
    assert (sheet["total_assets"], sheet["total_liabilities"]) == ("0.00", "200.00")


@pytest.mark.parametrize(
    "beside",
    [
        # One balance: two purchases of 100.00 and 50.00, and 350.00 owed after them.
        (None, "350.00"),
        # What can still be spent, which falls as the card is used.
        ("4900.00", "4850.00"),
        # A credit on the card, printed below zero.
        ("-250.00", "-200.00"),
    ],
    ids=["one-balance", "available-balance", "wholly-in-credit"],
)
async def test_a_card_balance_that_the_books_cannot_take_as_owed_is_not_used(client, upload, beside):
    rows = _beside([SHOP, {**TOPUP, "date": "2026-03-15"}], *beside)

    statement = await upload(_file(rows, institution="American Express", **NO_OWN_BALANCE))

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert "prints no opening" in says and WORKED_OUT not in says
    assert await _lines(client) == {"Expense - Groceries": "150.00"}
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31&currency=SGD")
    assert (sheet["total_assets"], sheet["total_liabilities"]) == ("0.00", "150.00")


async def test_a_second_reading_without_the_printed_balances_does_not_replace_one_that_prints_them(client, upload):
    upload.reads_again(_file(_beside([PAY, MISREAD], "1500.00", "400.00"), **NO_OWN_BALANCE))

    statement = await upload(_file([PAY, MISREAD]))

    status, says = await _page(client, statement)
    assert status == "approved", says
    assert "lead to 400.00, but it prints 1400.00" in says and WORKED_OUT not in says
    assert await _assets(client) == "1400.00"  # The closing that the file prints.


async def test_a_broker_file_with_one_closing_missing_is_booked(client, db, upload):
    db.add(
        FxRate(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 3, 1),
            source="test",
        )
    )
    await db.commit()
    rows = [
        _row("2026-03-04", "CASH DIVIDEND", "40.00", "IN"),
        _row("2026-03-06", "CASH DIVIDEND", "7.00", "IN", "USD"),
    ]
    balances = [
        {"currency": "SGD", "opening": "100.00", "closing": "140.00"},
        {"currency": "USD", "opening": "3.00", "closing": None},
    ]
    held = {"symbol": "VOO", "quantity": "2", "market_value": "900.00", "currency": "SGD", "asset_type": "stock"}
    payload = _file(rows, institution="Moomoo", opening_balance=None, closing_balance=None, balances=balances)
    statement = await upload({**payload, "positions": [held]})

    status, says = await _page(client, statement)
    assert status == "approved", says
    # 140.00 SGD and 7.00 USD of cash, and what the list holds.
    assert await _assets(client) == "1049.45"


@pytest.mark.parametrize(
    "missing,says",
    [
        pytest.param({"period_start": None, "period_end": None}, "names no period", id="no-period"),
        pytest.param({"currency": None}, "names no currency: SGD is used", id="no-currency"),
    ],
)
async def test_what_a_file_does_not_name_is_taken_from_what_is_known(client, upload, missing, says):
    rows = [{**PAY, "currency": None}, {**SHOP, "currency": None}] if "currency" in missing else [PAY, SHOP]
    statement = await upload(_file(rows, **missing))

    status, said = await _page(client, statement)
    assert status == "approved", said
    assert says in said
    assert await _lines(client) == {"Income - Salary": "500.00", "Expense - Groceries": "100.00"}


async def _read_again(client: AsyncClient, statement: str) -> None:
    started = await client.post(f"/statements/{statement}/runs", json={"kind": "extract"})
    assert started.status_code == 202, started.text
    await wait_for_parse_tasks()


async def test_a_file_in_the_books_is_read_again_and_a_failed_reading_keeps_the_old_one(client, upload):
    statement = await upload(_file([PAY, MISREAD]))

    upload.reads(_file([PAY, SHOP]))
    await _read_again(client, statement)
    assert (await _page(client, statement))[0] == "approved"
    better = {"Income - Salary": "500.00", "Expense - Groceries": "100.00"}
    assert await _lines(client) == better

    for failing in (None, _file([], opening_balance=None, closing_balance=None)):
        upload.reads(failing)
        await _read_again(client, statement)
        assert (await _page(client, statement))[0] == "approved"
        assert await _lines(client) == better
        assert await _assets(client) == "1400.00"


async def test_a_file_that_waited_for_an_approval_is_booked_at_the_start(client, db: AsyncSession, db_engine, upload):
    statement = await upload(_file([PAY, SHOP]))
    # As the file was left before: read, and not in the books.
    stored = await db.get(StatementSummary, statement)
    stored.status = BankStatementStatus.PARSED
    await db.commit()
    started = await client.put("/book/judgements", json={"about": "out GROCER", "category": "DINING"})
    assert started.status_code == 204, started.text
    assert await _lines(client) == {}

    await convert_old_books(async_sessionmaker(db_engine, expire_on_commit=False))

    assert (await _page(client, statement))[0] == "approved"
    assert await _lines(client) == {"Income - Salary": "500.00", "Expense - Dining": "100.00"}


async def test_a_file_is_removed_while_an_earlier_one_that_does_not_add_up_opens_at_zero(client):
    bank = await _account(client, "DBS Savings", "ASSET")
    march = _bank_csv("2026-03-01", "2026-03-31", "0.00", "400.00", [("2026-03-05", "Salary", "", "500.00")])
    await _upload(client, "march.csv", march, "DBS", account_id=bank)
    april = _bank_csv("2026-04-01", "2026-04-30", "400.00", "450.00", [("2026-04-05", "Gift", "", "50.00")])
    second = await _upload(client, "april.csv", april, "DBS", account_id=bank)

    removed = await client.delete(f"/statements/{second}")

    assert removed.status_code == 204, removed.text
    assert (await _balances(client))["DBS Savings"] == Decimal("400.00")


THREE_MONTHS = [
    _file([PAY, SHOP]),
    _file(
        [_row("2026-04-09", "GROCER", "100.00", "OUT")],
        period_start="2026-04-01",
        period_end="2026-04-30",
        opening_balance="1400.00",
        closing_balance="1300.00",
    ),
    _file(
        [_row("2026-05-05", "PAY ACME", "500.00", "IN")],
        period_start="2026-05-01",
        period_end="2026-05-31",
        opening_balance="1300.00",
        closing_balance="1800.00",
    ),
]


@pytest.mark.parametrize(
    ("removed", "opens", "at_month_ends", "salary", "groceries"),
    [
        (0, ("2026-04-01", "1400.00"), ["0.00", "1300.00", "1800.00"], "500.00", "100.00"),
        (1, ("2026-03-01", "1000.00"), ["1400.00", "1400.00", "1800.00"], "1000.00", "100.00"),
        (2, ("2026-03-01", "1000.00"), ["1400.00", "1300.00", "1300.00"], "500.00", "200.00"),
    ],
    ids=["first", "middle", "last"],
)
async def test_removing_one_file_of_three_keeps_what_the_others_print(
    client, upload, removed, opens, at_month_ends, salary, groceries
):
    statements = [await upload(month) for month in THREE_MONTHS]

    assert (await client.delete(f"/statements/{statements[removed]}")).status_code == 204

    entries = (await _get(client, "/journal-entries?limit=100"))["items"]
    assert [
        (entry["entry_date"], entry["lines"][0]["amount"]) for entry in entries if entry["memo"] == "Opening balance"
    ] == [opens]
    sheets = [
        await _get(client, f"/reports/balance-sheet?as_of_date={day}&currency=SGD")
        for day in ("2026-03-31", "2026-04-30", "2026-05-31")
    ]
    assert [sheet["total_assets"] for sheet in sheets] == at_month_ends
    assert await _lines(client) == {"Income - Salary": salary, "Expense - Groceries": groceries}


async def test_a_person_says_the_account_and_the_books_follow(client, upload):
    """A file waits for its account, and is in the books once it is said. It can be said again later."""
    accounts = [await _account(client, name, "ASSET") for name in ("DBS Savings", "DBS Joint")]
    statement = await upload(_file([PAY, SHOP], account_last4=None))
    assert await _page(client, statement) == (
        "parsed",
        "The file does not state its account number, and it may be of more than one of your DBS accounts. "
        "Say which account it is of.",
    )

    async def held() -> list[Decimal]:
        balances = await _balances(client)
        return [balances.get(name, Decimal("0")) for name in ("DBS Savings", "DBS Joint")]

    for account, now_holds in zip(accounts, (["1400.00", "0"], ["0", "1400.00"]), strict=True):
        said = await client.patch(f"/statements/{statement}", json={"account_id": account})
        assert said.status_code == 200, said.text
        assert (said.json()["status"], said.json()["account_id"]) == ("approved", account)
        assert await held() == [Decimal(amount) for amount in now_holds]
        assert await _lines(client) == {"Income - Salary": "500.00", "Expense - Groceries": "100.00"}


BROKER = {**_broker_file(MARCH, _holding("NVDA", "50", "6000.00")), "institution": "Moomoo"}


@pytest.mark.parametrize(
    ("payload", "left_open"),
    [
        (_file([PAY, SHOP]), None),
        (_file([PAY, MISREAD]), "march.pdf leaves SGD 1000.00 open: its rows do not lead to the printed closing."),
        # A file that prints no balance is not an open point: its own page says so.
        (_file([PAY, SHOP], opening_balance=None, closing_balance=None), None),
        pytest.param(BROKER, None, marks=pytest.mark.no_ledger_journey(reason="A broker file books no entry")),
        # A balance worked out from the rows proves nothing, and leaves nothing open when the rows add up.
        (_file(_beside(THREE, "1500.00", "1400.00", "1350.00"), **NO_OWN_BALANCE), None),
        (
            _file(_beside([PAY, MISREAD, TOPUP], "1500.00", "1400.00", "1350.00"), **NO_OWN_BALANCE),
            "march.pdf leaves SGD 1000.00 open: its rows do not lead to the printed closing.",
        ),
    ],
    ids=["adds-up", "does-not-add-up", "prints-no-balance", "broker-only", "worked-out", "worked-out-and-breaks"],
)
async def test_the_box_of_the_reports_names_what_a_file_leaves_open(client, upload, payload, left_open):
    statement = await upload(payload)

    package = await _get(client, "/reports/package?start_date=2026-01-01&end_date=2026-12-31&currency=SGD")
    points = package["readiness"].get("open_points", [])

    assert [(point["says"], point["href"]) for point in points if point["kind"] == "file"] == (
        [(left_open, f"/statements/{statement}")] if left_open else []
    )
    # What a file leaves open holds no report back.
    assert package["readiness"]["blockers"] == []
