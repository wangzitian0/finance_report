"""User-case journeys through the public API (UC-07, 16, 22, 25, 29, 35, 44, 49, 50, and journeys without a mark).

Every expected amount is worked out by hand from the rows and entries the journey sends in. The files are CSV exports,
which the product reads without a model; the one column-mapping journey uses the shared fake model. The books are
checked again after each test (``conftest.py``).
"""

import base64
import hashlib
import json
import secrets
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import fitz
import httpx
import pytest
from httpx import AsyncClient
from pydantic_ai.models.function import DeltaToolCall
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


async def _say(client: AsyncClient, statement: str, text: str, category: str) -> None:
    """The person says on the page of the statement what one of its rows was."""
    rows = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    about = next(f"event {row['event_id']}" for row in rows if row["text"] == text)
    said = await client.put("/book/judgements", json={"about": about, "category": category})
    assert said.status_code == 204, said.text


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


async def _cash_sections(client: AsyncClient, start: str, end: str) -> tuple[Decimal, Decimal, Decimal]:
    summary = (await _get(client, f"/reports/cash-flow?start_date={start}&end_date={end}"))["summary"]
    return (
        Decimal(summary["operating_activities"]),
        Decimal(summary["investing_activities"]),
        Decimal(summary["financing_activities"]),
    )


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
    assert (await _balances(client))["DBS Savings"] == Decimal("4500.00")
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "0.00", "0.00")
    assert _totals(await _income(client, "2026-04-01", "2026-04-30")) == _money("5000.00", "1500.00", "3500.00")
    assert (await _get(client, f"/statements/{fixed}"))["status"] == "parsed"


@pytest.mark.uc("UC-22")
async def test_a_row_is_booked_on_an_account_that_the_person_makes_for_it(client: AsyncClient) -> None:
    """The statement is in the books at once. The account of the rent is not there yet, so the person makes it."""
    bank = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-05-02", "Salary", "", "5000.00"), ("2026-05-05", "Rent", "1500.00", "")]
    statement = await _upload(
        client,
        "may.csv",
        _bank_csv("2026-05-01", "2026-05-31", "1000.00", "4500.00", rows),
        "DBS",
        account_id=bank,
    )
    assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"
    booked = _money("5000.00", "1500.00", "3500.00")
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == booked
    before = await _balances(client)

    rent = await _account(client, "Housing Rent", "EXPENSE")
    assert {name: amount for name, amount in (await _balances(client)).items() if amount} == before

    await _post_entry(client, "2026-05-05", rent, bank, "1500.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Housing Rent"]) == (Decimal("4500.00"), Decimal("1500.00"))
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == booked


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


@pytest.mark.uc("UC-07")
async def test_unfamiliar_column_names_are_mapped_and_the_amounts_and_dates_reach_the_books(
    client: AsyncClient, fake_llm
) -> None:
    """No built-in profile knows these headers, so the model names the columns and the product reads the values.

    The model stand-in returns column names only: every amount and date asserted here comes out of the file.
    """
    switched = await client.patch(
        "/users/me/settings", json={"enable_ai_classification": False, "auto_accept_ai_suggestions": False}
    )
    assert switched.status_code == 200, switched.text
    mapping = {
        "date": "Booked On",
        "description": "Narrative",
        "amount": None,
        "debit": "Paid Out",
        "credit": "Paid In",
        "currency": "Ccy",
    }
    asked = fake_llm(lambda _prompt: json.dumps(mapping))
    bank = await _account(client, "Neighbourhood Savings", "ASSET")
    export = (
        b"Booked On,Narrative,Paid Out,Paid In,Ccy\n"
        b'02/05/2026,PAYROLL ACME,,"3,200.00",SGD\n'
        b"13/05/2026,TOWN COUNCIL,81.35,,SGD\n"
        b"28/05/2026,KOPITIAM,6.40,,SGD\n"
    )

    statement = await _upload(client, "union.csv", export, "Neighbourhood Credit Union", account_id=bank)

    assert len(asked) == 1
    assert "Booked On | Narrative | Paid Out | Paid In | Ccy" in str(asked[0])
    review = await _get(client, f"/statements/{statement}/review")
    assert len(review["transactions"]) == 3
    assert [
        (row["txn_date"], row["description"], row["direction"], Decimal(row["amount"]))
        for row in review["transactions"]
    ] == [
        ("2026-05-02", "PAYROLL ACME", "IN", Decimal("3200.00")),
        ("2026-05-13", "TOWN COUNCIL", "OUT", Decimal("81.35")),
        ("2026-05-28", "KOPITIAM", "OUT", Decimal("6.40")),
    ]
    envelope = await client.post(
        f"/statements/{statement}/review-envelopes",
        json={
            "source_result_digest": review["source_result_digest"],
            "account_id": bank,
            "currency": "SGD",
            "period_start": "2026-05-01",
            "period_end": "2026-05-31",
            "opening_balance": "100.00",
            "closing_balance": "3212.25",
            "rationale": "Balances of the May passbook",
        },
    )
    assert envelope.status_code == 200, envelope.text
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    assert (await _balances(client))["Neighbourhood Savings"] == Decimal("3212.25")
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("3200.00", "87.75", "3112.25")
    # The books check does not tell which accounts the cash flow treats as cash: 100.00 + 3200.00 - 81.35 - 6.40.
    cash = await _get(client, "/reports/cash-flow?start_date=2026-05-01&end_date=2026-05-31")
    assert Decimal(cash["summary"]["ending_cash"]) == Decimal("3212.25")


async def _statuses(client: AsyncClient) -> dict[str, str]:
    journal = (await _get(client, "/journal-entries"))["items"]
    return {entry["memo"]: entry["status"] for entry in journal}


@pytest.mark.old_path
async def test_one_batch_decision_clears_the_review_queue_without_booking_anything_twice(
    client: AsyncClient,
) -> None:
    bank = await _account(client, "DBS Savings", "ASSET")
    income = await _account(client, "Consulting Income", "INCOME")
    rent = await _account(client, "Office Rent", "EXPENSE")
    power = await _account(client, "Utilities", "EXPENSE")
    # Booked by hand some days before the bank shows them, in other words.
    for day, debit, credit, amount in [
        ("2026-05-02", bank, income, "2400.00"),
        ("2026-05-05", rent, bank, "900.00"),
        ("2026-05-09", power, bank, "130.00"),
    ]:
        await _post_entry(client, day, debit, credit, amount)
    rows = [
        ("2026-05-04", "CONSULTING PAYMENT INV41", "", "2400.00"),
        ("2026-05-08", "GIRO LANDLORD PTE", "900.00", ""),
        ("2026-05-12", "SP SERVICES", "130.00", ""),
    ]
    statement = await _upload(
        client,
        "may.csv",
        _bank_csv("2026-05-01", "2026-05-31", "0.00", "1370.00", rows),
        "DBS",
        account_id=bank,
    )
    run = await client.post("/reconciliation/runs", json={"statement_id": statement})
    assert run.status_code == 200, run.text
    pending = (await _get(client, "/reconciliation/pending"))["items"]
    assert len(pending) == 3
    ids = {match["transaction"]["description"]: match["id"] for match in pending}
    before = await _balances(client)

    accepted = await client.post(
        "/reconciliation/matches",
        json={"action": "accept", "match_ids": [ids["CONSULTING PAYMENT INV41"], ids["GIRO LANDLORD PTE"]]},
    )
    assert accepted.status_code == 200, accepted.text
    assert (accepted.json()["approved_count"], accepted.json()["journal_entries_reconciled"]) == (2, 2)
    left = (await _get(client, "/reconciliation/pending"))["items"]
    assert [match["id"] for match in left] == [ids["SP SERVICES"]]
    statuses = await _statuses(client)
    assert len(statuses) == 3
    assert statuses == {
        "Entry of 2026-05-02": "reconciled",
        "Entry of 2026-05-05": "reconciled",
        "Entry of 2026-05-09": "posted",
    }

    rejected = await client.post(
        "/reconciliation/matches", json={"action": "reject", "match_ids": [ids["SP SERVICES"]]}
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["rejected_count"] == 1
    assert (await _get(client, "/reconciliation/pending"))["total"] == 0
    still_open = (await _get(client, f"/reconciliation/unmatched?statement_id={statement}"))["items"]
    assert [row["description"] for row in still_open] == ["SP SERVICES"]
    assert (await _get(client, "/journal-entries"))["total"] == 3
    assert await _balances(client) == before
    assert before["DBS Savings"] == Decimal("1370.00")


@pytest.mark.old_path
async def test_batch_approval_waits_for_the_checks_and_commits_all_of_it_or_nothing(client: AsyncClient) -> None:
    """A batch is refused while a consistency check is open, and one unacceptable match refuses the whole batch.

    No UC-23 mark: the case is titled "Batch Rule Commit", and the product has no rule that a user can commit.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    income = await _account(client, "Consulting Income", "INCOME")
    power = await _account(client, "Utilities", "EXPENSE")
    rent = await _account(client, "Office Rent", "EXPENSE")
    for day, debit, credit, amount in [
        ("2026-05-02", bank, income, "2400.00"),
        ("2026-05-05", power, bank, "130.00"),
        # Booked at the old rent. The bank takes 918.00: more than 1% away, so it can not be accepted as it is.
        ("2026-05-09", rent, bank, "900.00"),
    ]:
        await _post_entry(client, day, debit, credit, amount)
    rows = [
        ("2026-05-04", "CONSULTING PAYMENT INV41", "", "2400.00"),
        ("2026-05-07", "SP SERVICES", "130.00", ""),
        ("2026-05-09", "Entry of 2026-05-09", "918.00", ""),
    ]
    statement = await _upload(
        client,
        "may.csv",
        # The same transaction line twice: the duplicate check has something to say.
        _bank_csv(
            "2026-05-01",
            "2026-05-31",
            "0.00",
            "1340.00",
            [*rows, ("2026-05-20", "ATM", "6.00", ""), ("2026-05-20", "ATM", "6.00", "")],
        ),
        "DBS",
        account_id=bank,
    )
    run = await client.post("/reconciliation/runs", json={"statement_id": statement})
    assert run.status_code == 200, run.text
    pending = (await _get(client, "/reconciliation/pending"))["items"]
    ids = {match["transaction"]["description"]: match["id"] for match in pending}
    assert sorted(ids) == ["CONSULTING PAYMENT INV41", "Entry of 2026-05-09", "SP SERVICES"]
    checks = await client.post("/reconciliation/consistency-checks/runs", json={"statement_id": statement})
    assert checks.status_code == 200, checks.text
    blocking = [check for check in checks.json()["items"] if check["severity"] != "low"]
    assert blocking, checks.json()
    before = await _balances(client)

    async def decide(*descriptions: str) -> httpx.Response:
        return await client.post(
            "/reconciliation/matches",
            json={"action": "accept", "match_ids": [ids[name] for name in descriptions]},
        )

    async def assert_nothing_committed() -> None:
        assert (await _get(client, "/reconciliation/pending"))["total"] == 3
        assert set((await _statuses(client)).values()) == {"posted"}
        assert await _balances(client) == before

    refused = await decide("CONSULTING PAYMENT INV41", "SP SERVICES")
    assert refused.status_code == 409, refused.text
    await assert_nothing_committed()

    for check in blocking:
        resolved = await client.post(
            f"/reconciliation/consistency-checks/{check['id']}/resolutions", json={"action": "approve"}
        )
        assert resolved.status_code == 200, resolved.text

    refused = await decide("CONSULTING PAYMENT INV41", "SP SERVICES", "Entry of 2026-05-09")
    assert refused.status_code >= 400, refused.text
    assert "Amount mismatch" in refused.text
    await assert_nothing_committed()

    accepted = await decide("CONSULTING PAYMENT INV41", "SP SERVICES")
    assert accepted.status_code == 200, accepted.text
    assert (accepted.json()["approved_count"], accepted.json()["journal_entries_reconciled"]) == (2, 2)
    assert await _statuses(client) == {
        "Entry of 2026-05-02": "reconciled",
        "Entry of 2026-05-05": "reconciled",
        "Entry of 2026-05-09": "posted",
    }
    assert [match["id"] for match in (await _get(client, "/reconciliation/pending"))["items"]] == [
        ids["Entry of 2026-05-09"]
    ]
    assert await _balances(client) == before


@pytest.mark.uc("UC-29")
async def test_card_refund_lowers_the_expense_and_the_bank_payment_clears_the_card_once(
    client: AsyncClient,
) -> None:
    bank = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Visa Card", "LIABILITY")
    await _upload(
        client,
        "bank.csv",
        _bank_csv("2026-05-01", "2026-05-31", "1000.00", "830.00", [("2026-05-22", "VISA PAYMENT", "170.00", "")]),
        "DBS",
        account_id=bank,
    )
    card_rows = [
        ("2026-05-04", "SUPERMARKET", "200.00", ""),
        ("2026-05-09", "SUPERMARKET REFUND", "", "30.00"),
        ("2026-05-22", "VISA PAYMENT", "", "170.00"),
    ]
    card_statement = await _upload(
        client,
        "card.csv",
        _bank_csv("2026-05-01", "2026-05-31", "0.00", "0.00", card_rows),
        "DBS",
        account_id=card,
    )
    await _say(client, card_statement, "SUPERMARKET", "GROCERIES")
    await _say(client, card_statement, "SUPERMARKET REFUND", "GROCERIES")

    # The opening balance, the two sides of the payment, the purchase and the refund.
    assert (await _get(client, "/journal-entries"))["total"] == 5
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Visa Card"], balances["Expense - Groceries"]) == (
        Decimal("830.00"),
        Decimal("0.00"),
        Decimal("170.00"),
    )
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "170.00", "-170.00")
    # The only cash that moved is the card payment.
    assert await _cash_sections(client, "2026-05-01", "2026-05-31") == _money("0.00", "0.00", "-170.00")


@pytest.fixture
def price_providers(monkeypatch: pytest.MonkeyPatch):
    """Stand in for the two price providers at the HTTP transport; any other outbound request fails the test.

    Returns the closing prices to answer with, by symbol, each dated yesterday in SGD.
    """
    closes: dict[str, str] = {}
    yesterday = datetime.combine(date.today() - timedelta(days=1), time(12, 0), tzinfo=UTC)

    async def answer(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host == "query1.finance.yahoo.com":
            close = float(closes[request.url.path.rsplit("/", 1)[-1]])
            quote = {"meta": {"currency": "SGD"}, "timestamp": [int(yesterday.timestamp())]}
            quote["indicators"] = {"quote": [{"close": [close]}]}
            return httpx.Response(200, json={"chart": {"result": [quote]}})
        if request.url.host == "stooq.com":
            return httpx.Response(200, text="Date,Open,High,Low,Close,Volume\n")
        raise AssertionError(f"unexpected outbound request to {request.url.host}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    return closes


@pytest.mark.uc("UC-35")
async def test_price_refresh_turns_a_purchase_at_cost_into_an_unrealized_gain(
    client: AsyncClient, price_providers
) -> None:
    today = date.today()
    bank = await _account(client, "DBS Savings", "ASSET")
    salary = await _account(client, "Salary", "INCOME")
    await _post_entry(client, (today - timedelta(days=30)).isoformat(), bank, salary, "5000.00")
    trade = await client.post(
        "/portfolio/trades",
        json={
            "side": "BUY",
            "transaction_date": (today - timedelta(days=20)).isoformat(),
            "asset_identifier": "ACME",
            "quantity": "10",
            "unit_price": "100.00",
            "currency": "SGD",
            "cash_account_id": bank,
        },
    )
    assert trade.status_code == 201, trade.text

    async def holding() -> tuple[Decimal, Decimal, Decimal]:
        items = (await _get(client, "/portfolio/holdings"))["items"]
        assert len(items) == 1
        return tuple(Decimal(items[0][key]) for key in ("cost_basis", "market_value", "unrealized_pnl"))

    assert await holding() == _money("1000.00", "1000.00", "0.00")

    price_providers["ACME"] = "120.00"
    synced = await client.post(
        "/pricing/stocks/syncs",
        json={
            "symbols": ["ACME"],
            "start_date": (today - timedelta(days=7)).isoformat(),
            "end_date": today.isoformat(),
        },
    )
    assert synced.status_code == 200, synced.text
    assert synced.json()["inserted"] == 1

    assert await holding() == _money("1000.00", "1200.00", "200.00")
    sheet = await _get(client, f"/reports/balance-sheet?as_of_date={today.isoformat()}")
    # 4000.00 of cash left, the shares at their cost of 1000.00, and the 200.00 the new price adds.
    assert Decimal(sheet["total_assets"]) == Decimal("5200.00")
    assert sheet["is_balanced"] is True


async def _ask(client: AsyncClient, message: str) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """Send one chat message. Return the session and the server-sent events, without the keep-alive comments."""
    response = await client.post("/chat", json={"message": message})
    assert response.status_code == 200, response.text
    events = []
    for frame in response.text.split("\n\n"):
        lines = [line for line in frame.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        assert len(lines) == 2, frame
        events.append((lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: "))))
    return response.headers["X-Session-Id"], events


@pytest.mark.uc("UC-50")
async def test_assistant_answers_a_plain_question_with_a_read_tool_over_the_callers_own_books(
    client: AsyncClient, public_client: AsyncClient, fake_llm
) -> None:
    """The model stand-in picks the tool and its dates; the product runs the tool and streams the answer.

    The stand-in words its answer from what the tool returned, so a missing or wrong tool result gives no such answer.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    salary = await _account(client, "Salary", "INCOME")
    rent = await _account(client, "Rent", "EXPENSE")
    await _post_entry(client, "2026-04-30", rent, bank, "999.00")  # the month before the one asked about
    await _post_entry(client, "2026-05-01", bank, salary, "5000.00")
    await _post_entry(client, "2026-05-31", rent, bank, "1500.00")
    # Another user's books for the same month must not reach the answer.
    signed_up = await public_client.post(
        "/auth/register",
        json={"email": "neighbour@example.com", "name": "Neighbour", "password": secrets.token_urlsafe(24)},
    )
    assert signed_up.status_code == 201, signed_up.text
    public_client.headers["Authorization"] = f"Bearer {signed_up.json()['access_token']}"
    their_bank = await _account(public_client, "Their Bank", "ASSET")
    their_pay = await _account(public_client, "Their Pay", "INCOME")
    await _post_entry(public_client, "2026-05-15", their_bank, their_pay, "88888.00")

    question = "What did I earn and spend in May 2026?"

    def model(content: Any):
        if content == question:
            arguments = json.dumps({"start_date": "2026-05-01", "end_date": "2026-05-31"})
            return {0: DeltaToolCall(name="get_income_statement", json_args=arguments, tool_call_id="may")}
        report = json.loads(content)
        return f"In May 2026 you earned {report['total_income']} SGD and spent {report['total_expenses']} SGD."

    asked = fake_llm(model)
    before = await _balances(client)

    session_id, events = await _ask(client, question)

    # The question, then what the tool read for the model.
    assert len(asked) == 2
    assert asked[0] == question
    # The instructions carry a summary of the books, and it is the caller's alone: 5000.00 - 1500.00 - 999.00.
    assert '"equity": "SGD 2501.00"' in asked.requests[0][-1].instructions
    names = [name for name, _payload in events]
    assert len(names) >= 3, events
    assert (names[0], names[-1], set(names[1:-1])) == ("meta", "done", {"delta"}), events
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == (
        "In May 2026 you earned 5000.00 SGD and spent 1500.00 SGD.\n\nThe above analysis is for reference only."
    )
    sessions = (await _get(client, f"/chat/history?session_id={session_id}"))["sessions"]
    assert len(sessions) == 1
    assert [(turn["role"], turn["content"]) for turn in sessions[0]["messages"]] == [
        ("user", question),
        ("assistant", answer),
    ]
    # Asking reads the books and changes nothing in them.
    assert (await _get(client, "/journal-entries"))["total"] == 3
    assert await _balances(client) == before


async def test_mortgage_instalment_is_booked_once_with_principal_off_the_loan_and_interest_as_expense(
    client: AsyncClient,
) -> None:
    """Two instalments of the same amount, each typed by hand before the bank statement arrives.

    Each typed entry takes the place of its row. The split of an imported row is the UC-25 journey below.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    loan = await _account(client, "HDB Loan", "LIABILITY")
    interest = await _account(client, "Loan Interest", "EXPENSE")
    opened = await client.post(
        "/accounts/opening-balances",
        json={"entry_date": "2026-04-30", "balances": {bank: "10000.00", loan: "300000.00"}},
    )
    assert opened.status_code == 201, opened.text
    for day, principal, interest_part in [("2026-05-05", "1200.00", "800.00"), ("2026-06-05", "1203.20", "796.80")]:
        draft = await client.post(
            "/journal-entries",
            json={
                "entry_date": day,
                "memo": f"HDB LOAN INSTALMENT {day}",
                "lines": [
                    {
                        "account_id": loan,
                        "direction": "DEBIT",
                        "amount": principal,
                        "currency": "SGD",
                        "tags": {"economic_category": "LOAN_PRINCIPAL"},
                    },
                    {"account_id": interest, "direction": "DEBIT", "amount": interest_part, "currency": "SGD"},
                    {"account_id": bank, "direction": "CREDIT", "amount": "2000.00", "currency": "SGD"},
                ],
            },
        )
        assert draft.status_code == 201, draft.text
        posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
        assert posted.status_code == 200, posted.text

    # The bank shows one amount for each instalment. Neither is booked a second time.
    rows = [
        ("2026-05-05", "HDB LOAN INSTALMENT 2026-05-05", "2000.00", ""),
        ("2026-06-05", "HDB LOAN INSTALMENT 2026-06-05", "2000.00", ""),
    ]
    await _upload(
        client,
        "loan.csv",
        _bank_csv("2026-05-01", "2026-06-30", "10000.00", "6000.00", rows),
        "DBS",
        account_id=bank,
    )
    # The opening balances and the two instalments.
    assert (await _get(client, "/journal-entries"))["total"] == 3
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["HDB Loan"], balances["Loan Interest"]) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
        Decimal("1596.80"),
    )
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "800.00", "-800.00")
    assert _totals(await _income(client, "2026-06-01", "2026-06-30")) == _money("0.00", "796.80", "-796.80")
    # Cash flow by section: operating (interest), investing, financing (principal).
    assert await _cash_sections(client, "2026-05-01", "2026-05-31") == _money("-800.00", "0.00", "-1200.00")
    assert await _cash_sections(client, "2026-06-01", "2026-06-30") == _money("-796.80", "0.00", "-1203.20")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-06-30")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
    )


@pytest.mark.uc("UC-25")
async def test_imported_mortgage_instalment_is_split_into_principal_and_interest_in_one_entry(
    client: AsyncClient,
) -> None:
    """The bank shows one amount for each instalment. The person types its parts as the lender's letter states them.

    The loan takes the principal, the expense takes the interest, and the bank pays once. A wrong split is voided and
    entered again. The product computes no amortization schedule: the person types both shares.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    loan = await _account(client, "HDB Loan", "LIABILITY")
    interest = await _account(client, "Loan Interest", "EXPENSE")
    opened = await client.post(
        "/accounts/opening-balances",
        json={"entry_date": "2026-04-30", "balances": {bank: "10000.00", loan: "300000.00"}},
    )
    assert opened.status_code == 201, opened.text
    rows = [
        ("2026-05-05", "HDB LOAN INSTALMENT MAY", "2000.00", ""),
        ("2026-06-05", "HDB LOAN INSTALMENT JUN", "2000.00", ""),
    ]
    statement = await _upload(
        client,
        "loan.csv",
        _bank_csv("2026-05-01", "2026-06-30", "10000.00", "6000.00", rows),
        "DBS",
        account_id=bank,
    )
    assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"

    async def split(day: str, principal: str, interest_part: str) -> str:
        # On the form the person says that what goes to the loan is principal.
        parts = [(loan, "DEBIT", principal), (interest, "DEBIT", interest_part), (bank, "CREDIT", "2000.00")]
        lines = [
            {"account_id": account, "direction": side, "amount": amount, "currency": "SGD"}
            for account, side, amount in parts
        ]
        lines[0]["tags"] = {"economic_category": "LOAN_PRINCIPAL"}
        entry = {"entry_date": day, "memo": "Lender's repayment letter", "lines": lines}
        draft = await client.post("/journal-entries", json=entry)
        if draft.status_code != 201:
            return draft.text
        posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
        assert posted.status_code == 200, posted.text
        return draft.json()["id"]

    # One dollar short of the row: nothing is booked.
    assert "not balanced" in await split("2026-05-05", "1200.00", "799.00")
    await split("2026-05-05", "1200.00", "800.00")
    # June is typed wrong, voided and typed again.
    wrong = await split("2026-06-05", "1302.30", "697.70")
    voided = await client.post(f"/journal-entries/{wrong}/voidings", json={"reason": "Typed wrong"})
    assert voided.status_code == 200, voided.text
    await split("2026-06-05", "1203.20", "796.80")

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["HDB Loan"], balances["Loan Interest"]) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
        Decimal("1596.80"),
    )
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "800.00", "-800.00")
    assert _totals(await _income(client, "2026-06-01", "2026-06-30")) == _money("0.00", "796.80", "-796.80")
    # Cash flow by section: operating (interest), investing, financing (principal).
    assert await _cash_sections(client, "2026-05-01", "2026-05-31") == _money("-800.00", "0.00", "-1200.00")
    assert await _cash_sections(client, "2026-06-01", "2026-06-30") == _money("-796.80", "0.00", "-1203.20")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-06-30")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
    )


async def _open_rows(client: AsyncClient, statement_id: str, count: int) -> dict[str, str]:
    rows = (await _get(client, f"/reconciliation/unmatched?statement_id={statement_id}"))["items"]
    assert len(rows) == count
    return {row["description"]: row["id"] for row in rows}


@pytest.mark.old_path
@pytest.mark.uc("UC-25")
async def test_the_reviewer_splits_an_imported_instalment_and_a_split_one_cent_short_is_refused(
    client: AsyncClient,
) -> None:
    """The bank shows one amount for each instalment. The reviewer splits the row as the lender's letter states it.

    The loan takes the principal, the expense takes the interest, and the bank pays once. A wrong split is voided and
    entered again. The product computes no amortization schedule: the reviewer types both shares.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    loan = await _account(client, "HDB Loan", "LIABILITY")
    interest = await _account(client, "Loan Interest", "EXPENSE")
    opened = await client.post(
        "/accounts/opening-balances",
        json={"entry_date": "2026-04-30", "balances": {bank: "10000.00", loan: "300000.00"}},
    )
    assert opened.status_code == 201, opened.text
    rows = [
        ("2026-05-05", "HDB LOAN INSTALMENT MAY", "2000.00", ""),
        ("2026-06-05", "HDB LOAN INSTALMENT JUN", "2000.00", ""),
    ]
    statement = await _upload(
        client,
        "loan.csv",
        _bank_csv("2026-05-01", "2026-06-30", "10000.00", "6000.00", rows),
        "DBS",
        account_id=bank,
    )
    ids = await _open_rows(client, statement, 2)

    def split(principal: str, interest_part: str) -> dict[str, Any]:
        return {
            "rationale": "Lender's repayment letter",
            "legs": [
                {"account_id": loan, "intent": "loan_principal", "amount": principal},
                {
                    "account_id": interest,
                    "intent": "loan_interest",
                    "amount": interest_part,
                    "category": "INTEREST_EXPENSE",
                },
            ],
        }

    async def post(row: str, body: dict[str, Any]) -> httpx.Response:
        return await client.post(f"/reconciliation/unmatched/{row}/reviewed-dispositions", json=body)

    may = ids["HDB LOAN INSTALMENT MAY"]
    # One cent short of the row: nothing is booked.
    short = await post(may, split("1200.00", "799.99"))
    assert short.status_code == 400, short.text
    assert short.json()["detail"] == "Split amounts add up to 1999.99, not the transaction amount 2000.00"
    assert (await _get(client, "/journal-entries"))["total"] == 1

    posted = await post(may, split("1200.00", "800.00"))
    assert posted.status_code == 200, posted.text
    assert Decimal(posted.json()["total_amount"]) == Decimal("2000.00")
    # The same request again answers with the same entry.
    again = await post(may, split("1200.00", "800.00"))
    assert again.status_code == 200, again.text
    assert again.json()["id"] == posted.json()["id"]
    entry = await _get(client, f"/journal-entries/{posted.json()['id']}")
    assert sorted(
        (line["account_id"], line["direction"], Decimal(line["amount"])) for line in entry["lines"]
    ) == sorted(
        [
            (bank, "CREDIT", Decimal("2000.00")),
            (loan, "DEBIT", Decimal("1200.00")),
            (interest, "DEBIT", Decimal("800.00")),
        ]
    )

    # June is typed wrong, voided and typed again.
    june = ids["HDB LOAN INSTALMENT JUN"]
    wrong = await post(june, split("1302.30", "697.70"))
    assert wrong.status_code == 200, wrong.text
    voided = await client.post(f"/journal-entries/{wrong.json()['id']}/voidings", json={"reason": "Typed wrong"})
    assert voided.status_code == 200, voided.text
    assert list(await _open_rows(client, statement, 1)) == ["HDB LOAN INSTALMENT JUN"]
    corrected = await post(june, split("1203.20", "796.80"))
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["id"] != wrong.json()["id"]
    approved = await _approve(client, statement)
    assert approved.status_code == 200, approved.text

    # The opening balances, the two instalments, and the voided entry with its reversal. Approval added nothing.
    entries = (await _get(client, "/journal-entries"))["items"]
    assert sorted(entry["status"] for entry in entries) == ["posted"] * 4 + ["void"]
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["HDB Loan"], balances["Loan Interest"]) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
        Decimal("1596.80"),
    )
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "800.00", "-800.00")
    assert _totals(await _income(client, "2026-06-01", "2026-06-30")) == _money("0.00", "796.80", "-796.80")
    # Cash flow by section: operating (interest), investing, financing (principal).
    assert await _cash_sections(client, "2026-05-01", "2026-05-31") == _money("-800.00", "0.00", "-1200.00")
    assert await _cash_sections(client, "2026-06-01", "2026-06-30") == _money("-796.80", "0.00", "-1203.20")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-06-30")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("6000.00"),
        Decimal("297596.80"),
    )


@pytest.mark.uc("UC-49")
async def test_a_dearer_or_doubled_subscription_charge_is_flagged_and_other_repeated_spending_is_not(
    client: AsyncClient,
) -> None:
    """Three monthly charges make a subscription. April charges more, and charges twice.

    A cleaner paid each fortnight and a supermarket visited monthly with another total each time are not subscriptions.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    cleaner_days = ["01-02", "01-16", "01-30", "02-13", "02-27", "03-13", "03-27", "04-10"]
    # 1000.00 - 3 x 15.98 - (80.00 + 95.00 + 70.00) - 7 x 40.00 = 427.06
    first_quarter = [
        ("2026-01-05", "NETFLIX.COM 0105", "15.98", ""),
        ("2026-02-05", "NETFLIX.COM 0205", "15.98", ""),
        ("2026-03-05", "NETFLIX.COM 0305", "15.98", ""),
        ("2026-01-08", "SUPERMARKET", "80.00", ""),
        ("2026-02-08", "SUPERMARKET", "95.00", ""),
        ("2026-03-08", "SUPERMARKET", "70.00", ""),
        *[(f"2026-{day}", "SPARKLE CLEANERS", "40.00", "") for day in cleaner_days[:7]],
    ]
    # 427.06 - 2 x 25.98 - 120.00 - 40.00 - 25.98 = 189.12
    april_and_may = [
        ("2026-04-05", "NETFLIX.COM 0405", "25.98", ""),
        ("2026-04-06", "NETFLIX.COM 0406", "25.98", ""),
        ("2026-04-08", "SUPERMARKET", "120.00", ""),
        ("2026-04-10", "SPARKLE CLEANERS", "40.00", ""),
        ("2026-05-05", "NETFLIX.COM 0505", "25.98", ""),
    ]
    quarter = await _upload(
        client,
        "q1.csv",
        _bank_csv("2026-01-01", "2026-03-31", "1000.00", "427.06", first_quarter),
        "DBS",
        account_id=bank,
    )
    # The first quarter is in the books. April and May are still in review.
    approved = await _approve(client, quarter, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    recent = await _upload(
        client,
        "april.csv",
        _bank_csv("2026-04-01", "2026-05-31", "427.06", "189.12", april_and_may),
        "DBS",
        account_id=bank,
    )
    rows = (await _get(client, f"/reconciliation/unmatched?statement_id={recent}"))["items"]
    assert len(rows) == 5

    signals = {}
    for row in rows:
        found = await _get(client, f"/reconciliation/transactions/{row['id']}/anomalies")
        signals[row["txn_date"]] = [(item["anomaly_type"], item["message"]) for item in found]
    higher = "Recurring charge is higher than before: 25.98 SGD, at most 15.98 SGD in the last three months."
    twice = "Second charge in one month for a recurring charge; the other was on 2026-04-05."
    assert signals == {
        "2026-04-05": [("RECURRING_PRICE_INCREASE", higher)],
        "2026-04-06": [("RECURRING_SECOND_CHARGE", twice)],
        "2026-04-08": [],
        "2026-04-10": [],
        # The new price is the usual one a month later.
        "2026-05-05": [],
    }

    # The same two charges, and no other recurring one, reach the review queue. They inform and hold nothing back.
    run = await client.post("/reconciliation/consistency-checks/runs", json={"statement_id": recent})
    assert run.status_code == 200, run.text
    checks = (await _get(client, "/reconciliation/consistency-checks?check_type=anomaly&limit=200"))["items"]
    recurring = sorted(
        (check["details"]["date"], check["details"]["anomaly_type"], check["severity"], check["details"]["message"])
        for check in checks
        if check["details"]["anomaly_type"].startswith("RECURRING_")
    )
    assert recurring == [
        ("2026-04-05", "RECURRING_PRICE_INCREASE", "low", higher),
        ("2026-04-06", "RECURRING_SECOND_CHARGE", "low", twice),
    ]
    queue = await _get(client, "/reconciliation/review-queue")
    assert queue["has_unresolved_checks"] is False
    listed = [check["details"]["anomaly_type"] for check in queue["consistency_checks"]]
    assert sorted(kind for kind in listed if kind.startswith("RECURRING_")) == [
        "RECURRING_PRICE_INCREASE",
        "RECURRING_SECOND_CHARGE",
    ]
    batch = await client.post("/reconciliation/matches", json={"action": "accept", "match_ids": []})
    assert batch.status_code == 200, batch.text


def _document(text: str, kind: str) -> bytes:
    """A one-page PDF, or a PNG picture of that page, with the text printed on it."""
    with fitz.open() as pages:
        page = pages.new_page(width=300, height=200)
        page.insert_text((20, 40), text)
        return pages.tobytes() if kind == "pdf" else page.get_pixmap().tobytes("png")


def _extraction(institution: str, rows: list[tuple[str, str, str, str]], **facts: str | None) -> str:
    """What the model stand-in reads off a document. Each row is (date, description, amount, direction)."""
    transactions = [
        {"date": day, "description": memo, "amount": amount, "direction": direction, "currency": "SGD"}
        for day, memo, amount, direction in rows
    ]
    return json.dumps({"institution": institution, "currency": "SGD", **facts, "transactions": transactions})


async def test_photographed_receipt_is_read_reviewed_and_booked(client: AsyncClient, fake_llm) -> None:
    """The picture names no account and prints no balances: the reviewer supplies them before it can be booked.

    No UC-12 mark: the camera capture on a phone is a page control, which the public API can not exercise.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    photo = _document("NTUC FairPrice 14/05/2026 TOTAL 23.45", "png")
    asked = fake_llm(_extraction("NTUC FairPrice", [("2026-05-14", "NTUC FAIRPRICE", "23.45", "OUT")]))
    switched = await client.patch(
        "/users/me/settings", json={"enable_ai_classification": False, "auto_accept_ai_suggestions": False}
    )
    assert switched.status_code == 200, switched.text

    uploaded = await client.post("/statements", files={"file": ("IMG_0412.png", photo, "image/png")})
    assert uploaded.status_code == 202, uploaded.text
    await wait_for_parse_tasks()
    statement = uploaded.json()["id"]

    # The model was shown the photo itself.
    # A picture without balances is read again, so the model is called more than once.
    assert len(asked) >= 1
    shown = [part.url for part in asked[0] if hasattr(part, "url")]
    assert shown == [f"data:image/png;base64,{base64.b64encode(photo).decode()}"]
    review = await _get(client, f"/statements/{statement}/review")
    assert len(review["transactions"]) == 1
    row = review["transactions"][0]
    assert (row["txn_date"], row["description"], row["direction"], Decimal(row["amount"])) == (
        "2026-05-14",
        "NTUC FAIRPRICE",
        "OUT",
        Decimal("23.45"),
    )
    assert (await _get(client, "/journal-entries"))["total"] == 0
    refused = await _approve(client, statement, auto_fill_default_categories=True)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error_id"] == "custody_account_required"
    original = await client.get(f"/statements/{statement}/document")
    assert (original.status_code, original.headers["content-type"], original.content) == (200, "image/png", photo)

    envelope = await client.post(
        f"/statements/{statement}/review-envelopes",
        json={
            "source_result_digest": review["source_result_digest"],
            "account_id": bank,
            "currency": "SGD",
            "period_start": "2026-05-14",
            "period_end": "2026-05-14",
            "opening_balance": "500.00",
            "closing_balance": "476.55",
            "rationale": "Balances of the card account on the day of the receipt",
        },
    )
    assert envelope.status_code == 200, envelope.text
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    assert (await _balances(client))["DBS Savings"] == Decimal("476.55")
    assert _totals(await _income(client, "2026-05-14", "2026-05-14")) == _money("0.00", "23.45", "-23.45")


@pytest.mark.uc("UC-48")
async def test_balance_sheet_amount_drills_down_to_its_source_pdf(client: AsyncClient, fake_llm) -> None:
    """Balance sheet line, its journal lines, the source document of one of them, then the PDF itself.

    Only identifiers returned by the step before are followed, as the report pages do.
    """
    bank = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-05-02", "Salary", "5000.00", "IN"), ("2026-05-05", "Rent", "1500.00", "OUT")]
    fake_llm(
        _extraction(
            "DBS",
            rows,
            period_start="2026-05-01",
            period_end="2026-05-31",
            opening_balance="1000.00",
            closing_balance="4500.00",
        )
    )
    switched = await client.patch(
        "/users/me/settings", json={"enable_ai_classification": False, "auto_accept_ai_suggestions": False}
    )
    assert switched.status_code == 200, switched.text
    pdf = _document("DBS statement May 2026", "pdf")
    uploaded = await client.post(
        "/statements",
        files={"file": ("may.pdf", pdf, "application/pdf")},
        data={"institution": "DBS", "account_id": bank},
    )
    assert uploaded.status_code == 202, uploaded.text
    await wait_for_parse_tasks()
    approved = await _approve(client, uploaded.json()["id"], auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    # A second statement of another account: the drill-down must not lead to it.
    other = await _account(client, "DBS Holiday Fund", "ASSET")
    fake_llm(
        _extraction(
            "DBS",
            [("2026-05-09", "Gift", "70.00", "IN")],
            period_start="2026-05-01",
            period_end="2026-05-31",
            opening_balance="0.00",
            closing_balance="70.00",
        )
    )
    second = await client.post(
        "/statements",
        files={"file": ("fund.pdf", _document("DBS holiday fund May 2026", "pdf"), "application/pdf")},
        data={"institution": "DBS", "account_id": other},
    )
    assert second.status_code == 202, second.text
    await wait_for_parse_tasks()
    approved = await _approve(client, second.json()["id"], auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text

    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-05-31")
    assert {item["name"]: Decimal(item["amount"]) for item in sheet["assets"]} == {
        "DBS Savings": Decimal("4500.00"),
        "DBS Holiday Fund": Decimal("70.00"),
    }
    line = next(item for item in sheet["assets"] if item["name"] == "DBS Savings")
    behind = await _get(client, f"/reports/account-lineage?account_id={line['account_id']}&as_of_date=2026-05-31")
    assert len(behind["lines"]) == 3
    assert sorted(Decimal(item["amount"]) for item in behind["lines"]) == [
        Decimal("-1500.00"),
        Decimal("1000.00"),
        Decimal("5000.00"),
    ]
    salary = next(item for item in behind["lines"] if Decimal(item["amount"]) == Decimal("5000.00"))

    trail = await _get(
        client,
        f"/statements/evidence-lineage?entity_type=journal_line&entity_id={salary['journal_line_id']}"
        "&direction=upstream",
    )
    assert trail["blockers"] == []
    documents = [node for node in trail["nodes"] if node["node_kind"] == "source_document"]
    assert len(documents) == 1
    assert (documents[0]["properties"]["original_filename"], documents[0]["properties"]["file_hash"]) == (
        "may.pdf",
        hashlib.sha256(pdf).hexdigest(),
    )
    assert documents[0]["properties"]["statement_id"] == uploaded.json()["id"]
    original = await client.get(f"/statements/{documents[0]['properties']['statement_id']}/document")
    assert (original.status_code, original.headers["content-type"], original.content) == (200, "application/pdf", pdf)
    facts = [node for node in trail["nodes"] if node["node_kind"] == "atomic_fact"]
    assert len(facts) == 1
    assert (facts[0]["properties"]["txn_date"], Decimal(facts[0]["properties"]["amount"])) == (
        "2026-05-02",
        Decimal("5000.00"),
    )
