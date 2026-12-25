"""A person removes a statement and uploads the same file again: the books are as if they had never removed it."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import fitz
import pytest
from httpx import AsyncClient

from src.config import settings
from src.extraction.base.validation import split_multi_account_extraction
from src.extraction.extension.service import ExtractionService
from tests.integration.test_core_journeys_books import _approve_if_waiting, _flows
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_user_case_journeys import (
    _account,
    _approve,
    _balances,
    _bank_csv,
    _get,
    _money,
    _upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-09")]
MARCH = ("2026-03-01", "2026-03-31")
FILE = _bank_csv(
    *MARCH, "1000.00", "1450.00", [("2026-03-05", "PAY ACME", "", "500.00"), ("2026-03-08", "HAWKER", "50.00", "")]
)


async def _remove(client: AsyncClient, statement: str) -> None:
    removed = await client.delete(f"/statements/{statement}")
    assert removed.status_code == 204, removed.text


@pytest.mark.parametrize("times", [1, 2])
async def test_the_same_file_again(client: AsyncClient, model_names_rows, times: int) -> None:
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    for _ in range(times):
        await _remove(client, statement)
        assert await _flows(client) == _money("0.00", "0.00", "0.00")

        statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
        await _approve_if_waiting(client, statement)

        assert await _flows(client) == _money("500.00", "50.00", "450.00")
        assert (await _balances(client))["DBS Savings"] == Decimal("1450.00")
    listed = (await _get(client, "/statements"))["items"]
    assert [item["id"] for item in listed] == [statement]


async def test_the_same_file_again_when_the_model_places_nothing(client: AsyncClient, model_places_nothing) -> None:
    dbs = await _account(client, "DBS Savings", "ASSET")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    await _remove(client, statement)

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, again)

    assert await _flows(client) == _money("500.00", "50.00", "450.00")


async def test_a_file_that_is_still_listed_is_refused(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)

    again = await client.post("/statements", files={"file": ("dbs.csv", FILE, "text/csv")}, data={"institution": "DBS"})

    assert again.status_code == 409, again.text


async def test_a_file_that_was_removed_before_it_was_approved(client: AsyncClient, model_places_nothing) -> None:
    """No account is known the first time. The second upload names one."""
    first = await _upload(client, "dbs.csv", FILE, "DBS")
    await _remove(client, first)
    second = await _upload(client, "dbs.csv", FILE, "DBS")
    await _remove(client, second)
    dbs = await _account(client, "DBS Savings", "ASSET")

    third = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, third)

    assert await _flows(client) == _money("500.00", "50.00", "450.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("1450.00")


@pytest.mark.parametrize("confidence", [95, 30], ids=["the-model-is-sure", "it-is-not"])
async def test_what_a_person_decided_stays(client: AsyncClient, model_names_rows, confidence: int) -> None:
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"}, confidence=confidence)
    dbs = await _account(client, "DBS Savings", "ASSET")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    [meal] = [
        row
        for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]
        if row["description"] == "HAWKER"
    ]
    named = await client.post(
        "/statements/corrections", json={"transaction_id": meal["id"], "corrected_category": "TRAVEL"}
    )
    assert named.status_code == 201, named.text

    async def expenses() -> dict[str, str]:
        shown = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31")
        return {line["name"]: line["amount"] for line in shown["expenses"]}

    corrected = await expenses()
    await _remove(client, statement)

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, again)

    assert await expenses() == corrected


@pytest.mark.parametrize("model_names_it", [True, False], ids=["then-the-model-is-sure", "the-model-places-nothing"])
@pytest.mark.parametrize("split", [True, False], ids=["in-two-parts", "in-one"])
async def test_a_row_that_a_person_booked_by_hand_is_booked_so_again(
    client: AsyncClient, model_names_rows, model_places_nothing, monkeypatch, split: bool, model_names_it: bool
) -> None:
    """The person says on the page of open rows where the money went, not only which category it is."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    trip, gift = await _account(client, "Bali trip", "EXPENSE"), await _account(client, "Gifts", "EXPENSE")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    [meal] = [
        row
        for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]
        if row["description"] == "HAWKER"
    ]
    parts = [
        {"account_id": trip, "intent": "expense", "amount": "30.00", "category": "Trip"},
        {"account_id": gift, "intent": "expense", "amount": "20.00", "category": "Gift"},
    ]
    whole = {"intent": "expense", "counter_account_id": trip, "category": "Trip"}
    booked = await client.post(
        f"/reconciliation/unmatched/{meal['id']}/reviewed-dispositions",
        json={"rationale": "Paid on the trip", **({"legs": parts} if split else whole)},
    )
    assert booked.status_code == 200, booked.text
    await _approve_if_waiting(client, statement)

    async def expenses() -> dict[str, str]:
        shown = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31")
        return {line["name"]: line["amount"] for line in shown["expenses"]}

    decided = await expenses()
    assert decided == ({"Bali trip": "30.00", "Gifts": "20.00"} if split else {"Bali trip": "50.00"})
    await _remove(client, statement)
    if model_names_it:
        monkeypatch.setattr(settings, "enable_ai_classification", True)
        model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    await _approve_if_waiting(client, again)

    assert await expenses() == decided
    assert (await _balances(client))["DBS Savings"] == Decimal("1450.00")


async def test_a_category_given_after_the_second_upload_is_the_one_that_counts(
    client: AsyncClient, model_places_nothing
) -> None:
    dbs = await _account(client, "DBS Savings", "ASSET")
    trip = await _account(client, "Bali trip", "EXPENSE")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    [meal] = [
        row["id"]
        for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]
        if row["description"] == "HAWKER"
    ]
    booked = await client.post(
        f"/reconciliation/unmatched/{meal}/reviewed-dispositions",
        json={"rationale": "Paid on the trip", "intent": "expense", "counter_account_id": trip, "category": "Trip"},
    )
    assert booked.status_code == 200, booked.text
    await _remove(client, statement)

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    named = await client.post("/statements/corrections", json={"transaction_id": meal, "corrected_category": "DINING"})
    assert named.status_code == 201, named.text
    await _approve_if_waiting(client, again)

    shown = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31")
    assert {line["name"]: line["amount"] for line in shown["expenses"]} == {"Expense - Dining": "50.00"}


async def test_an_entry_that_the_person_voided_does_not_come_back(client: AsyncClient, model_places_nothing) -> None:
    dbs = await _account(client, "DBS Savings", "ASSET")
    trip = await _account(client, "Bali trip", "EXPENSE")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    [meal] = [
        row["id"]
        for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]
        if row["description"] == "HAWKER"
    ]
    booked = await client.post(
        f"/reconciliation/unmatched/{meal}/reviewed-dispositions",
        json={"rationale": "Paid on the trip", "intent": "expense", "counter_account_id": trip, "category": "Trip"},
    )
    assert booked.status_code == 200, booked.text
    voided = await client.post(f"/journal-entries/{booked.json()['id']}/voidings", json={"reason": "Not ours"})
    assert voided.is_success, voided.text
    await _remove(client, statement)

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=dbs)
    held = await _approve(client, again, auto_fill_default_categories=True)

    assert (held.status_code, held.json()["error_id"]) == (409, "economic_disposition_required"), held.text
    assert "voided_transaction_needs_decision" in held.text
    assert await _flows(client) == _money("0.00", "0.00", "0.00")


@pytest.mark.parametrize("second", ["DBS Savings", "DBS Joint"])
async def test_the_account_is_chosen_at_the_approval_each_time(
    client: AsyncClient, model_names_rows, second: str
) -> None:
    """The file prints no account number, so its rows have no account while a person has not approved it."""
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})
    accounts = {name: await _account(client, name, "ASSET") for name in ("DBS Savings", "DBS Joint")}
    for name in ("DBS Savings", second, "DBS Savings"):
        statement = await _upload(client, "dbs.csv", FILE, "DBS")
        approved = await _approve(client, statement, account_id=accounts[name], auto_fill_default_categories=True)
        assert approved.status_code == 200, approved.text

        assert await _flows(client) == _money("500.00", "50.00", "450.00")
        held = await _balances(client)
        assert {account: held.get(account, Decimal("0")) for account in accounts} == {
            account: Decimal("1450.00") if account == name else Decimal("0") for account in accounts
        }
        await _remove(client, statement)
    await _approve(client, await _upload(client, "dbs.csv", FILE, "DBS"), account_id=accounts[second])


async def test_the_same_file_goes_to_another_account(client: AsyncClient, model_names_rows) -> None:
    """It was uploaded to the wrong account, so the person removes it and uploads it to the right one."""
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})
    wrong, right = await _account(client, "DBS Savings", "ASSET"), await _account(client, "DBS Joint", "ASSET")
    statement = await _upload(client, "dbs.csv", FILE, "DBS", account_id=wrong)
    await _approve_if_waiting(client, statement)
    await _remove(client, statement)

    again = await _upload(client, "dbs.csv", FILE, "DBS", account_id=right)
    await _approve_if_waiting(client, again)

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["DBS Joint"]) == (Decimal("0.00"), Decimal("1450.00"))
    assert await _flows(client) == _money("500.00", "50.00", "450.00")


async def test_a_third_file_of_the_same_rows_is_read(client: AsyncClient, model_names_rows) -> None:
    """Two files got their account at the approval, so each holds a row for one event. The third one can be of both."""
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-03-05", "PAY ACME", "", "500.00"), ("2026-03-08", "HAWKER", "50.00", "")]
    periods = [("2026-03-01", "2026-03-31"), ("2026-03-05", "2026-03-31"), ("2026-03-05", "2026-04-02")]
    for number, (start, end) in enumerate(periods):
        file = _bank_csv(start, end, "1000.00", "1450.00", rows)
        given = {"account_id": dbs} if number == 2 else {}
        statement = await _upload(client, f"{number}.csv", file, "DBS", **given)
        if (await _get(client, f"/statements/{statement}/review"))["status"] != "approved":
            approved = await _approve(client, statement, account_id=dbs, auto_fill_default_categories=True)
            assert approved.status_code == 200, approved.text

        assert (await _balances(client))["DBS Savings"] == Decimal("1450.00")
        assert await _flows(client) == _money("500.00", "50.00", "450.00")


def _pdf_of_two_accounts() -> tuple[bytes, list[dict]]:
    """The file, and what the model reads on it: a salary on one account, a rent on the other."""
    accounts = [
        ("1234", "1000.00", "1500.00", "PAY ACME", "500.00", "IN"),
        ("5678", "900.00", "800.00", "RENT", "100.00", "OUT"),
    ]
    with fitz.open() as document:
        page = document.new_page()
        for number, (last4, opening, closing, name, amount, _) in enumerate(accounts):
            line = f"Account {last4} opening {opening} closing {closing} 2026-03-05 {name} {amount}"
            page.insert_text((72, 72 + 16 * number), line)
        content = document.tobytes()
    return content, [
        {
            "account_last4": last4,
            "currency": "SGD",
            "period_start": MARCH[0],
            "period_end": MARCH[1],
            "opening_balance": opening,
            "closing_balance": closing,
            "transactions": [
                {
                    "date": "2026-03-05",
                    "description": name,
                    "amount": amount,
                    "direction": direction,
                    "currency": "SGD",
                }
            ],
        }
        for last4, opening, closing, name, amount, direction in accounts
    ]


async def test_a_file_of_two_accounts_comes_back_whole(client: AsyncClient, model_names_rows, monkeypatch) -> None:
    model_names_rows({"PAY ACME": "SALARY", "RENT": "HOUSING"})
    file, accounts = _pdf_of_two_accounts()

    async def read(*_args, **_kwargs):
        return split_multi_account_extraction({"institution": "DBS", "accounts": deepcopy(accounts)}), None

    monkeypatch.setattr(ExtractionService, "_extract_vision_source", read)

    async def upload_and_approve() -> list[str]:
        await _upload(client, "both.pdf", file, "DBS")
        listed = [item["id"] for item in (await _get(client, "/statements"))["items"]]
        for statement in listed:
            if (await _get(client, f"/statements/{statement}/review"))["status"] != "approved":
                approved = await _approve(
                    client, statement, auto_fill_default_categories=True, create_account_if_missing=True
                )
                assert approved.status_code == 200, approved.text
        return listed

    first = await upload_and_approve()
    booked = await _flows(client), sorted((await _balances(client)).values())
    assert (len(first), booked[0]) == (2, _money("500.00", "100.00", "400.00"))

    await _remove(client, first[0])
    refused = await client.post(
        "/statements", files={"file": ("both.pdf", file, "application/pdf")}, data={"institution": "DBS"}
    )
    assert refused.status_code == 409, refused.text
    await _remove(client, first[1])
    assert await _flows(client) == _money("0.00", "0.00", "0.00")

    assert set(await upload_and_approve()).isdisjoint(first)
    assert (await _flows(client), sorted((await _balances(client)).values())) == booked
