"""Money that moves between two accounts of the user is one event, although each of the two statements shows it.

The books must hold it once, in whichever order the statements are approved and whether or not matching ran in
between. It is neither income nor expense. Two payments of the same amount stay two. Every expected number is worked
out by hand from the rows that the test sends in.
"""

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from src.config import settings
from src.reconciliation.extension import transaction_classification
from src.reconciliation.extension.transaction_classification import CategoryProposal
from tests.integration.test_user_case_journeys import (
    _account,
    _approve,
    _balances,
    _bank_csv,
    _get,
    _income,
    _money,
    _review_row,
    _totals,
    _upload,
)

pytestmark = pytest.mark.integration

PAID = "CITI CARD PAYMENT"
RECEIVED = "PAYMENT RECEIVED - THANK YOU"


async def _books(client: AsyncClient) -> dict[str, str]:
    return {
        "bank": await _account(client, "DBS Savings", "ASSET"),
        "card": await _account(client, "Citi Card", "LIABILITY"),
    }


async def _statement(
    client: AsyncClient, account: str, name: str, opening: str, closing: str, rows: list[tuple[str, str, str, str]]
) -> str:
    content = _bank_csv("2026-05-01", "2026-05-31", opening, closing, rows)
    return await _upload(client, f"{name}.csv", content, "DBS", account_id=account)


async def _rows(client: AsyncClient, statement: str) -> list[dict]:
    return (await _get(client, f"/statements/{statement}/review"))["transactions"]


async def _decide(client: AsyncClient, statement: str, description: str, intent: str, counter: str) -> None:
    for row in await _rows(client, statement):
        if row["description"] == description:
            await _review_row(client, row["id"], intent, counter)


async def _approve_bank(client: AsyncClient, statement: str, account: str, descriptions: list[str]) -> None:
    """The person says that each of these bank rows repays the card, then approves."""
    for description in descriptions:
        await _decide(client, statement, description, "card_repayment", account)
    approved = await _approve(client, statement)
    assert approved.status_code == 200, approved.text


async def _approve_filled(client: AsyncClient, statement: str) -> None:
    """The Approve button: what has no category yet gets the default one."""
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text


async def _match(client: AsyncClient) -> None:
    run = await client.post("/reconciliation/runs", json={})
    assert run.status_code == 200, run.text


async def _money_in_books(client: AsyncClient) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Bank balance, card debt, income and expense."""
    balances = await _balances(client)
    income, expenses, _net = _totals(await _income(client, "2026-05-01", "2026-05-31"))
    return balances["DBS Savings"], balances["Citi Card"], income, expenses


def _by_hand(bank: str, card: str, income: str, expenses: str) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    return Decimal(bank), Decimal(card), Decimal(income), Decimal(expenses)


async def _repay_once(client: AsyncClient, *, card_first: bool, matching: bool, received_on: str) -> None:
    """1000.00 in the bank pays 170.00 to a card that also bought 200.00 of groceries."""
    books = await _books(client)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "-30.00",
        [("2026-05-04", "SUPERMARKET", "200.00", ""), (received_on, RECEIVED, "", "170.00")],
    )

    async def approve_bank() -> None:
        await _approve_bank(client, bank, books["card"], [PAID])

    async def approve_card() -> None:
        await _approve_filled(client, card)

    first, second = (approve_card, approve_bank) if card_first else (approve_bank, approve_card)
    await first()
    if matching:
        await _match(client)
    await second()


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("received_on", ["2026-05-20", "2026-05-23"], ids=["same day", "three days apart"])
@pytest.mark.parametrize("matching", [False, True], ids=["approval alone", "matching ran"])
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_a_card_repayment_on_two_statements_is_booked_once(
    client: AsyncClient, card_first: bool, matching: bool, received_on: str
) -> None:
    await _repay_once(client, card_first=card_first, matching=matching, received_on=received_on)

    # The bank paid 170.00 once, the card owes 200.00 - 170.00, and only the groceries are spending.
    assert await _money_in_books(client) == _by_hand("830.00", "30.00", "0.00", "200.00")


@pytest.mark.parametrize("matching", [False, True], ids=["approval alone", "matching ran"])
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_two_repayments_of_the_same_amount_stay_two(
    client: AsyncClient, card_first: bool, matching: bool
) -> None:
    books = await _books(client)
    bank = await _statement(
        client,
        books["bank"],
        "bank",
        "1000.00",
        "660.00",
        [("2026-05-08", PAID, "170.00", ""), ("2026-05-10", f"{PAID} AGAIN", "170.00", "")],
    )
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "-60.00",
        [
            ("2026-05-04", "SUPERMARKET", "400.00", ""),
            ("2026-05-09", RECEIVED, "", "170.00"),
            ("2026-05-11", f"{RECEIVED} AGAIN", "", "170.00"),
        ],
    )

    if card_first:
        await _approve_filled(client, card)
    else:
        await _approve_bank(client, bank, books["card"], [PAID, f"{PAID} AGAIN"])
    if matching:
        await _match(client)
    if card_first:
        await _approve_bank(client, bank, books["card"], [PAID, f"{PAID} AGAIN"])
    else:
        await _approve_filled(client, card)

    assert await _money_in_books(client) == _by_hand("660.00", "60.00", "0.00", "400.00")


@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_one_repayment_covers_one_of_two_equal_receipts(client: AsyncClient, card_first: bool) -> None:
    """The bank shows one payment. The card shows two receipts of 170.00: one of them is other money."""
    books = await _books(client)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "140.00",
        [
            ("2026-05-04", "SUPERMARKET", "200.00", ""),
            ("2026-05-16", "CASH AT THE COUNTER", "", "170.00"),
            ("2026-05-21", RECEIVED, "", "170.00"),
        ],
    )

    if card_first:
        await _approve_filled(client, card)
        await _approve_bank(client, bank, books["card"], [PAID])
    else:
        await _approve_bank(client, bank, books["card"], [PAID])
        await _approve_filled(client, card)

    # The receipt closest to the payment is the payment. The other one has no known source: it is filled as income.
    assert await _money_in_books(client) == _by_hand("830.00", "-140.00", "170.00", "200.00")
    [open_receipt] = [
        entry
        for entry in (await _get(client, "/journal-entries"))["items"]
        if entry["memo"] == "CASH AT THE COUNTER" and entry["status"] != "void"
    ]
    assert date.fromisoformat(open_receipt["entry_date"]) == date(2026, 5, 16)


@pytest.fixture
def model_names_rows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)

    def answer(categories: dict[str, str]) -> None:
        async def proposals(rows, _policy):
            return [CategoryProposal(category=categories[row.description], confidence=95) for row in rows]

        monkeypatch.setattr(transaction_classification, "propose_categories", proposals)

    return answer


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_a_receipt_the_model_reads_and_a_payment_the_person_reads_are_one(
    client: AsyncClient, model_names_rows, monkeypatch: pytest.MonkeyPatch, card_first: bool
) -> None:
    """The model places the card's line as a repayment, so it waits in Processing for the bank's side."""
    model_names_rows({RECEIVED: "CARD_REPAYMENT", "SUPERMARKET": "GROCERIES"})
    books = await _books(client)
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "-30.00",
        [("2026-05-04", "SUPERMARKET", "200.00", ""), ("2026-05-21", RECEIVED, "", "170.00")],
    )
    if card_first and (await _get(client, f"/statements/{card}/review"))["status"] != "approved":
        await _approve_filled(client, card)
    # The model places nothing on the bank row: the person decides it.
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    await _approve_bank(client, bank, books["card"], [PAID])
    if (await _get(client, f"/statements/{card}/review"))["status"] != "approved":
        await _approve_filled(client, card)

    assert await _money_in_books(client) == _by_hand("830.00", "30.00", "0.00", "200.00")
    summary = await _get(client, "/reconciliation/transfers/summary")
    assert Decimal(summary["current_balance"]) == Decimal("0.00")


@pytest.mark.parametrize("paying_first", [True, False], ids=["paying first", "receiving first"])
async def test_a_payment_into_another_account_of_the_user_is_booked_once(
    client: AsyncClient, paying_first: bool
) -> None:
    """The same rule for two bank accounts: a person books the money from DBS into OCBC, and both statements show it."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    sent = await _statement(client, dbs, "dbs", "1000.00", "500.00", [("2026-05-05", "TO OCBC", "500.00", "")])
    received = await _statement(client, ocbc, "ocbc", "200.00", "700.00", [("2026-05-06", "FROM DBS", "", "500.00")])

    async def approve_sent() -> None:
        await _decide(client, sent, "TO OCBC", "investment_purchase", ocbc)
        approved = await _approve(client, sent)
        assert approved.status_code == 200, approved.text

    async def approve_received() -> None:
        await _approve_filled(client, received)

    first, second = (approve_sent, approve_received) if paying_first else (approve_received, approve_sent)
    await first()
    await second()

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("500.00"), Decimal("700.00"))
    assert _totals(await _income(client, "2026-05-01", "2026-05-31")) == _money("0.00", "0.00", "0.00")


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_rejecting_one_statement_gives_the_other_row_back(client: AsyncClient, card_first: bool) -> None:
    """The bank statement was wrong. Its payment goes away, and the card's receipt can be booked from the card."""
    books = await _books(client)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "-30.00",
        [("2026-05-04", "SUPERMARKET", "200.00", ""), ("2026-05-20", RECEIVED, "", "170.00")],
    )
    if card_first:
        await _approve_filled(client, card)
        await _approve_bank(client, bank, books["card"], [PAID])
    else:
        await _approve_bank(client, bank, books["card"], [PAID])
        await _approve_filled(client, card)

    rejected = await client.post(f"/statements/{bank}/rejections", json={"notes": "wrong file"})
    assert rejected.status_code == 200, rejected.text
    unmatched = (await _get(client, "/reconciliation/unmatched"))["items"]
    assert [row["description"] for row in unmatched] == [RECEIVED]

    await _approve_filled(client, card)
    # The card's own rows: 200.00 spent, 170.00 received from a source that nothing names any more.
    _bank, card_balance, income, expense = await _money_in_books(client)
    assert (card_balance, income, expense) == (Decimal("30.00"), Decimal("170.00"), Decimal("200.00"))
