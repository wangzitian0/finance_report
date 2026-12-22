"""User-case journeys through the public API (UC-16, UC-22, UC-44, and the empty cash-flow proof).

Every expected amount is worked out by hand from the rows and entries the journey sends in. The files are CSV exports,
which the product reads without a model. The books are checked again after each test (``conftest.py``).
"""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from src.extraction import wait_for_parse_tasks

pytestmark = pytest.mark.integration

_BANK_HEADER = (
    "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,"
    "Statement Closing Balance,Date,Description,Debit Amount,Credit Amount\n"
)


def _bank_csv(start: str, end: str, opening: str, closing: str, rows: list[tuple[str, str, str, str]]) -> bytes:
    """One bank export. Each row is (date, description, money out, money in)."""
    body = "".join(
        f"SGD,{start},{end},{opening},{closing},{day},{memo},{out},{into}\n" for day, memo, out, into in rows
    )
    return (_BANK_HEADER + body).encode()


async def _account(client: AsyncClient, name: str, account_type: str) -> str:
    response = await client.post("/accounts", json={"name": name, "type": account_type, "currency": "SGD"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _upload(client: AsyncClient, filename: str, content: bytes, institution: str, **form: str) -> str:
    response = await client.post(
        "/statements",
        files={"file": (filename, content, "text/csv")},
        data={"institution": institution, **form},
    )
    assert response.status_code == 202, response.text
    await wait_for_parse_tasks()
    return response.json()["id"]


async def _get(client: AsyncClient, url: str) -> dict[str, Any]:
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


async def _approve(client: AsyncClient, statement_id: str, **options: Any):
    review = await _get(client, f"/statements/{statement_id}/review")
    return await client.post(
        f"/statements/{statement_id}/approvals",
        json={"expected_source_result_digest": review["source_result_digest"], **options},
    )


async def _balances(client: AsyncClient) -> dict[str, Decimal]:
    accounts = await _get(client, "/accounts?include_balance=true")
    return {item["name"]: Decimal(item["balance"]) for item in accounts["items"]}


async def _income(client: AsyncClient, start: str, end: str) -> dict[str, Any]:
    return await _get(client, f"/reports/income-statement?start_date={start}&end_date={end}")


def _totals(report: dict[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
    return (
        Decimal(report["total_income"]),
        Decimal(report["total_expenses"]),
        Decimal(report["net_income"]),
    )


def _money(income: str, expenses: str, net: str) -> tuple[Decimal, Decimal, Decimal]:
    return Decimal(income), Decimal(expenses), Decimal(net)


@pytest.mark.uc("UC-16")
async def test_bad_statement_is_kept_out_of_the_books_and_a_rejected_one_is_taken_back_out(
    client: AsyncClient,
) -> None:
    """A broken export never reaches the ledger, and a reject removes an approved statement's entries from it.

    Not covered, because the product does not do it: a rejection reason code, and keeping the note of a rejected CSV
    that was never approved.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    april_rows = [("2026-04-02", "Salary", "", "5000.00"), ("2026-04-05", "Rent", "1500.00", "")]
    april = await _upload(
        client,
        "april.csv",
        _bank_csv("2026-04-01", "2026-04-30", "1000.00", "4500.00", april_rows),
        "DBS",
        account_id=bank,
    )
    approved = await _approve(client, april, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    # The opening balance and one entry per row.
    assert (await _get(client, "/journal-entries"))["total"] == 3
    assert (await _balances(client))["DBS Savings"] == Decimal("4500.00")

    # Triage: the May export declares a closing balance its own rows do not reach (4500 + 800 - 250 = 5050).
    may_rows = [("2026-05-07", "Freelance Fee", "", "800.00"), ("2026-05-12", "Groceries", "250.00", "")]
    broken = await _upload(
        client,
        "may_broken.csv",
        _bank_csv("2026-05-01", "2026-05-31", "4500.00", "9999.00", may_rows),
        "DBS",
        account_id=bank,
    )
    triage = await _get(client, f"/statements/{broken}/review")
    assert (triage["status"], triage["balance_validated"], triage["issue_codes"]) == (
        "parsed",
        False,
        ["BALANCE_CHAIN_MISMATCH"],
    )
    refused = await _approve(client, broken, auto_fill_default_categories=True)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error_id"] == "balance_chain_mismatch"
    assert (await _get(client, "/journal-entries"))["total"] == 3

    # The reviewer rejects it. The same bytes are read again, so it comes back for review, still out of the books.
    rejected = await client.post(
        f"/statements/{broken}/rejections", json={"notes": "The closing balance on this export is wrong"}
    )
    assert rejected.status_code == 200, rejected.text
    await wait_for_parse_tasks()
    runs = (await _get(client, f"/statements/{broken}/runs"))["items"]
    reruns = [run for run in runs if run["trigger"] == "rerun"]
    assert len(reruns) == 1
    again = await _get(client, f"/statements/{broken}")
    assert (again["status"], again["balance_validated"]) == ("parsed", False)
    assert (await _get(client, "/journal-entries"))["total"] == 3
    assert (await _balances(client))["DBS Savings"] == Decimal("4500.00")

    # Recovery: the corrected export goes in.
    fixed = await _upload(
        client,
        "may_fixed.csv",
        _bank_csv("2026-05-01", "2026-05-31", "4500.00", "5050.00", may_rows),
        "DBS",
        account_id=bank,
    )
    approved = await _approve(client, fixed, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    assert (await _balances(client))["DBS Savings"] == Decimal("5050.00")
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("800.00", "250.00", "550.00")

    # It turns out to be the wrong file after all: rejecting the approved statement takes its entries back out.
    withdrawn = await client.post(f"/statements/{fixed}/rejections", json={"notes": "Wrong month's export"})
    assert withdrawn.status_code == 200, withdrawn.text
    await wait_for_parse_tasks()
    journal = (await _get(client, "/journal-entries"))["items"]
    # Opening balance, April's two rows, May's two rows and their two reversals.
    assert len(journal) == 7
    voided = [entry for entry in journal if entry["status"] == "void"]
    assert len(voided) == 2
    assert {(entry["memo"], entry["void_reason"]) for entry in voided} == {
        ("Freelance Fee", "Wrong month's export"),
        ("Groceries", "Wrong month's export"),
    }
    assert (await _balances(client))["DBS Savings"] == Decimal("4500.00")
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "0.00", "0.00")
    assert _totals(await _income(client, "2026-04-01", "2026-04-30")) == _money("5000.00", "1500.00", "3500.00")
    assert (await _get(client, f"/statements/{fixed}"))["status"] == "parsed"


@pytest.mark.uc("UC-22")
async def test_counter_account_made_during_review_posts_nothing_until_the_reviewer_confirms(
    client: AsyncClient,
) -> None:
    bank = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-05-02", "Salary", "", "5000.00"), ("2026-05-05", "Rent", "1500.00", "")]
    statement = await _upload(
        client,
        "may.csv",
        _bank_csv("2026-05-01", "2026-05-31", "1000.00", "4500.00", rows),
        "DBS",
        account_id=bank,
    )
    open_rows = await _get(client, f"/reconciliation/unmatched?statement_id={statement}")
    assert len(open_rows["items"]) == 2
    by_memo = {row["description"]: row["id"] for row in open_rows["items"]}
    choices = (await _get(client, "/accounts"))["items"]
    assert [item["name"] for item in choices] == ["DBS Savings"]

    # The reviewer makes the missing account. It is offered, and nothing else happens.
    rent_account = await _account(client, "Housing Rent", "EXPENSE")
    choices = (await _get(client, "/accounts"))["items"]
    assert len(choices) == 2
    assert {item["name"] for item in choices} == {"DBS Savings", "Housing Rent"}
    assert (await _get(client, "/journal-entries"))["total"] == 0
    refused = await _approve(client, statement)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_id"] == "economic_disposition_required"
    assert (await _get(client, "/journal-entries"))["total"] == 0

    # The reviewer confirms the account for the rent row.
    confirmed = await client.post(
        f"/reconciliation/unmatched/{by_memo['Rent']}/reviewed-dispositions",
        json={
            "intent": "expense",
            "counter_account_id": rent_account,
            "category": "Housing",
            "rationale": "Monthly rent",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    journal = (await _get(client, "/journal-entries"))["items"]
    assert len(journal) == 1
    assert len(journal[0]["lines"]) == 2
    assert {(line["account_id"], line["direction"], Decimal(line["amount"])) for line in journal[0]["lines"]} == {
        (rent_account, "DEBIT", Decimal("1500.00")),
        (bank, "CREDIT", Decimal("1500.00")),
    }
    still_open = (await _get(client, f"/reconciliation/unmatched?statement_id={statement}"))["items"]
    assert [row["description"] for row in still_open] == ["Salary"]

    salary_account = await _account(client, "Employer Salary", "INCOME")
    confirmed = await client.post(
        f"/reconciliation/unmatched/{by_memo['Salary']}/reviewed-dispositions",
        json={
            "intent": "income",
            "counter_account_id": salary_account,
            "category": "Salary",
            "rationale": "Monthly pay",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    approved = await _approve(client, statement)
    assert approved.status_code == 200, approved.text
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Housing Rent"], balances["Employer Salary"]) == (
        Decimal("4500.00"),
        Decimal("1500.00"),
        Decimal("5000.00"),
    )


async def _post_entry(client: AsyncClient, day: str, debit: str, credit: str, amount: str) -> None:
    draft = await client.post(
        "/journal-entries",
        json={
            "entry_date": day,
            "memo": f"Entry of {day}",
            "lines": [
                {"account_id": debit, "direction": "DEBIT", "amount": amount, "currency": "SGD"},
                {"account_id": credit, "direction": "CREDIT", "amount": amount, "currency": "SGD"},
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text


@pytest.mark.uc("UC-44")
async def test_income_statement_compares_three_months_column_by_column(client: AsyncClient) -> None:
    """Entries sit on the first and last day of each month, and one day outside the range on either side.

    Every month here has activity. A month without any gets no column at all, which this journey does not cover.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    salary = await _account(client, "Salary", "INCOME")
    rent = await _account(client, "Rent", "EXPENSE")
    food = await _account(client, "Groceries", "EXPENSE")

    for day, amount in [
        ("2026-01-31", "5000.00"),
        ("2026-02-01", "5200.00"),
        ("2026-03-31", "5200.00"),
        ("2026-04-01", "999.00"),
    ]:
        await _post_entry(client, day, bank, salary, amount)
    for day, account, amount in [
        ("2025-12-31", rent, "77.00"),
        ("2026-01-15", rent, "1500.00"),
        ("2026-02-14", food, "320.50"),
        ("2026-02-28", rent, "1500.00"),
        ("2026-03-01", rent, "1600.00"),
    ]:
        await _post_entry(client, day, account, bank, amount)

    report = await _income(client, "2026-01-01", "2026-03-31")

    assert len(report["trends"]) == 3
    assert [(column["period_start"], column["period_end"], _totals(column)) for column in report["trends"]] == [
        ("2026-01-01", "2026-01-31", _money("5000.00", "1500.00", "3500.00")),
        ("2026-02-01", "2026-02-28", _money("5200.00", "1820.50", "3379.50")),
        ("2026-03-01", "2026-03-31", _money("5200.00", "1600.00", "3600.00")),
    ]
    assert _totals(report) == _money("15400.00", "4920.50", "10479.50")
    assert (len(report["income"]), len(report["expenses"])) == (1, 2)
    assert {line["name"]: Decimal(line["amount"]) for line in report["income"] + report["expenses"]} == {
        "Salary": Decimal("15400.00"),
        "Rent": Decimal("4600.00"),
        "Groceries": Decimal("320.50"),
    }


async def test_cash_flow_stops_claiming_proven_empty_once_an_asset_line_has_no_statement(
    client: AsyncClient,
) -> None:
    """A positions export is a confirmed source with no cash account, so an empty cash flow is proven.

    Cash booked by hand into an asset account is backed by no statement: the empty report is then not proven.
    """
    broker = await _account(client, "Moomoo Securities", "ASSET")
    positions = (
        b"Symbol,Quantity,Current Price,Market Value,Currency,As Of Date\nAAA,10,100.00,1000.00,SGD,2026-02-28\n"
    )
    statement = await _upload(client, "positions.csv", positions, "Moomoo")
    review = await _get(client, f"/statements/{statement}/review")
    envelope = await client.post(
        f"/statements/{statement}/review-envelopes",
        json={
            "source_result_digest": review["source_result_digest"],
            "account_id": broker,
            "currency": "SGD",
            "period_start": "2026-02-28",
            "period_end": "2026-02-28",
            "opening_balance": "0.00",
            "closing_balance": "0.00",
            "rationale": "Positions export of 28 February",
        },
    )
    assert envelope.status_code == 200, envelope.text
    approved = await _approve(client, statement)
    assert approved.status_code == 200, approved.text

    cash_flow_url = "/reports/cash-flow?start_date=2026-01-01&end_date=2026-03-31"
    before = await _get(client, cash_flow_url)
    assert (before["proof_state"], before["proof_reasons"]) == ("proven", [])

    tin = await _account(client, "Petty Cash Tin", "ASSET")
    side_job = await _account(client, "Side Job", "INCOME")
    await _post_entry(client, "2026-03-10", tin, side_job, "75.00")

    after = await _get(client, cash_flow_url)
    assert (after["proof_state"], after["proof_reasons"]) == ("unproven", ["cash_identity_missing"])
