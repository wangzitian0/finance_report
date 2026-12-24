"""Money that moves between two accounts of the user is one event, although each of the two statements shows it.

The books must hold it once, in whichever order the statements are approved and whether or not matching ran in
between. It is neither income nor expense. Two payments of the same amount stay two. Every expected number is worked
out by hand from the rows that the test sends in.
"""

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.identity.extension.sql import User
from src.ledger import PROCESSING_ACCOUNT_CODE, AccountType
from src.ledger.orm.account import Account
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
    wait_for_parse_tasks,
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
    await wait_for_parse_tasks()  # the rejection queues a new read of the bank statement
    unmatched = (await _get(client, "/reconciliation/unmatched"))["items"]
    assert [row["description"] for row in unmatched] == [RECEIVED]

    await _approve_filled(client, card)
    # The card's own rows: 200.00 spent, 170.00 received from a source that nothing names any more.
    _bank, card_balance, income, expense = await _money_in_books(client)
    assert (card_balance, income, expense) == (Decimal("30.00"), Decimal("170.00"), Decimal("200.00"))


# A person's decision wins over the system: nothing below may void or re-route a booking that a person chose.


async def _statements(
    client: AsyncClient, books: dict[str, str], receipts: list[tuple[str, str]], card_closing: str
) -> tuple[str, str]:
    """The bank paid the card 170.00 on 05-20. The card bought 200.00 and shows ``receipts`` of 170.00."""
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    rows = [("2026-05-04", "SUPERMARKET", "200.00", "")]
    rows.extend((received_on, description, "", "170.00") for received_on, description in receipts)
    card = await _statement(client, books["card"], "card", "0.00", card_closing, rows)
    return bank, card


async def _review(client: AsyncClient, statement: str, description: str, intent: str, counter: str) -> dict:
    """The person says what one row is. The response tells whether that was booked."""
    [row] = [row for row in await _rows(client, statement) if row["description"] == description]
    body = {"intent": intent, "counter_account_id": counter, "rationale": "Statement review"}
    if intent == "income":
        body["category"] = "Money received"
    response = await client.post(f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions", json=body)
    return {"status": response.status_code, "body": response.json()}


async def _correct(client: AsyncClient, statement: str, description: str, category: str, account: str | None = None):
    [row] = [row for row in await _rows(client, statement) if row["description"] == description]
    body = {"transaction_id": row["id"], "corrected_category": category, "corrected_account_id": account}
    return await client.post("/statements/corrections", json=body)


async def _journal(client: AsyncClient) -> set[tuple[str, str]]:
    return {(entry["id"], entry["status"]) for entry in (await _get(client, "/journal-entries"))["items"]}


async def _general_income(client: AsyncClient) -> str:
    return await _account(client, "General Income (SGD)", "INCOME")


@pytest.mark.uc("UC-29")
async def test_a_receipt_a_person_booked_as_income_is_never_voided(client: AsyncClient) -> None:
    books = await _books(client)
    bank, card = await _statements(client, books, [("2026-05-20", RECEIVED)], "-30.00")
    chosen = await _review(client, card, RECEIVED, "income", await _general_income(client))
    assert chosen["status"] == 200, chosen["body"]
    await _approve_filled(client, card)
    before = await _journal(client)

    refused = await _review(client, bank, PAID, "card_repayment", books["card"])

    assert refused["status"] == 400, refused["body"]
    assert "already booked by a person's decision" in refused["body"]["detail"]
    assert await _journal(client) == before
    # The card holds its own rows: 200.00 bought, 170.00 received, which the person calls income.
    _bank, card_balance, income, expense = await _money_in_books(client)
    assert (card_balance, income, expense) == (Decimal("30.00"), Decimal("170.00"), Decimal("200.00"))

    # The person takes their decision back. The bank's side can then be booked, and it is the card's receipt.
    voided = await client.post(f"/journal-entries/{chosen['body']['id']}/voidings", json={"reason": "It was mine"})
    assert voided.status_code == 200, voided.text
    await _approve_bank(client, bank, books["card"], [PAID])
    await _match(client)
    assert await _money_in_books(client) == _by_hand("830.00", "30.00", "0.00", "200.00")


@pytest.mark.uc("UC-29")
async def test_a_receipt_read_as_income_after_the_bank_paid_is_not_booked_again(client: AsyncClient) -> None:
    books = await _books(client)
    bank, card = await _statements(client, books, [("2026-05-20", RECEIVED)], "-30.00")
    await _approve_bank(client, bank, books["card"], [PAID])
    before = await _journal(client)

    refused = await _review(client, card, RECEIVED, "income", await _general_income(client))

    assert refused["status"] == 400, refused["body"]
    assert "already in the books" in refused["body"]["detail"]
    assert await _journal(client) == before
    await _approve_filled(client, card)
    assert await _money_in_books(client) == _by_hand("830.00", "30.00", "0.00", "200.00")


@pytest.mark.uc("UC-29")
async def test_a_correction_of_the_receipt_is_never_undone(client: AsyncClient) -> None:
    books = await _books(client)
    bank, card = await _statements(client, books, [("2026-05-20", RECEIVED)], "-30.00")
    await _approve_filled(client, card)
    corrected = await _correct(client, card, RECEIVED, "OTHER_INCOME")
    assert corrected.status_code == 201, corrected.text
    before = await _journal(client)

    refused = await _review(client, bank, PAID, "card_repayment", books["card"])

    assert refused["status"] == 400, refused["body"]
    assert await _journal(client) == before


@pytest.mark.uc("UC-29")
async def test_a_bank_correction_cannot_book_over_the_receipt_a_person_corrected(client: AsyncClient) -> None:
    """The same conflict on the path that posts in a batch: the correction changes nothing.

    A principal payment is the correction that books the bank row straight against the card's account.
    """
    books = await _books(client)
    bank, card = await _statements(client, books, [("2026-05-20", RECEIVED)], "-30.00")
    await _approve_filled(client, bank)
    await _approve_filled(client, card)
    corrected = await _correct(client, card, RECEIVED, "OTHER_INCOME")
    assert corrected.status_code == 201, corrected.text
    before = await _journal(client)

    refused = await _correct(client, bank, PAID, "LOAN_PRINCIPAL", books["card"])

    assert refused.status_code == 400, refused.text
    assert await _journal(client) == before


@pytest.mark.uc("UC-29")
async def test_a_one_click_accepted_suggestion_is_the_persons_decision(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def proposals(rows, _policy):
        return [CategoryProposal(category="OTHER_INCOME", confidence=70) for _row in rows]

    books = await _books(client)
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(settings, "auto_accept_ai_suggestions", False)  # the suggestion waits for the person
    monkeypatch.setattr(transaction_classification, "propose_categories", proposals)
    card = await _statement(client, books["card"], "card", "0.00", "170.00", [("2026-05-20", RECEIVED, "", "170.00")])
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    [suggestion] = (await _get(client, "/statements/classification-suggestions"))["items"]
    accepted = await client.post(
        "/statements/classification-feedback",
        json={"suggestion_id": suggestion["suggestion_id"], "action": "accept"},
    )
    assert accepted.status_code == 201, accepted.text
    approved = await _approve(client, card)
    assert approved.status_code == 200, approved.text
    before = await _journal(client)

    refused = await _review(client, bank, PAID, "card_repayment", books["card"])

    assert refused["status"] == 400, refused["body"]
    assert await _journal(client) == before


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_a_persons_income_beside_the_receipt_of_the_payment_stays(client: AsyncClient, card_first: bool) -> None:
    """Two receipts on the card. The person says one is income: the payment is the other one."""
    books = await _books(client)
    bank, card = await _statements(
        client, books, [("2026-05-20", "CASH AT THE COUNTER"), ("2026-05-23", RECEIVED)], "140.00"
    )
    general = await _general_income(client)
    persons: set[tuple[str, str]] = set()

    async def read_cash_as_income() -> None:
        # The person's row has the payment's date: by date alone it would be taken for the receipt.
        chosen = await _review(client, card, "CASH AT THE COUNTER", "income", general)
        assert chosen["status"] == 200, chosen["body"]
        persons.add((chosen["body"]["id"], chosen["body"]["status"]))

    if card_first:
        await read_cash_as_income()
        await _approve_filled(client, card)
        await _approve_bank(client, bank, books["card"], [PAID])
    else:
        await _approve_bank(client, bank, books["card"], [PAID])
        await read_cash_as_income()
        await _approve_filled(client, card)

    assert await _money_in_books(client) == _by_hand("830.00", "-140.00", "170.00", "200.00")
    assert persons <= await _journal(client)


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("card_first", [False, True], ids=["bank first", "card first"])
async def test_a_receipt_the_model_cannot_place_gives_way_to_the_persons_payment(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, card_first: bool
) -> None:
    """With auto-accept on, a general account takes what the model cannot place. That is the system's booking."""

    async def proposals(rows, _policy):
        confidence = {RECEIVED: 30}
        return [
            CategoryProposal(
                category="GROCERIES" if row.description == "SUPERMARKET" else "OTHER_INCOME",
                confidence=confidence.get(row.description, 95),
            )
            for row in rows
        ]

    books = await _books(client)
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(transaction_classification, "propose_categories", proposals)
    card = await _statement(
        client,
        books["card"],
        "card",
        "0.00",
        "-30.00",
        [("2026-05-04", "SUPERMARKET", "200.00", ""), ("2026-05-20", RECEIVED, "", "170.00")],
    )
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    bank = await _statement(client, books["bank"], "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])

    async def approve_card() -> None:
        if (await _get(client, f"/statements/{card}/review"))["status"] != "approved":
            await _approve_filled(client, card)

    if card_first:
        await approve_card()
        await _approve_bank(client, bank, books["card"], [PAID])
    else:
        await _approve_bank(client, bank, books["card"], [PAID])
        await approve_card()

    assert await _money_in_books(client) == _by_hand("830.00", "30.00", "0.00", "200.00")


# Where the system posts a whole statement, one such row must not hold it: a held statement is a month missing from
# the reports. The row leaves its own account, and waits in Processing for the account it did not move.

_IN_TRANSIT = "processing_not_cleared: 170.00 SGD is still in transit"
_LEG_REASON = "the receipt is booked by the person as income, so the payment's other side is unexplained"


async def _loan_payments_after_the_person_booked_the_receipt(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, *, auto_accept: bool, payments: list[str]
) -> tuple[str, str, set[tuple[str, str]]]:
    """The person calls the loan's receipt income. The model then reads bank rows as payments of that loan."""

    async def proposals(rows, _policy):
        return [
            CategoryProposal(
                category="GROCERIES" if row.description == "SUPERMARKET" else "LOAN_PRINCIPAL", confidence=95
            )
            for row in rows
        ]

    books = await _books(client)
    loan = await _account(client, "Loans Payable (SGD)", "LIABILITY")
    receipt = await _statement(client, loan, "loan", "170.00", "0.00", [("2026-05-20", RECEIVED, "", "170.00")])
    chosen = await _review(client, receipt, RECEIVED, "income", await _general_income(client))
    assert chosen["status"] == 200, chosen["body"]
    persons = await _journal(client)

    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(settings, "auto_accept_ai_suggestions", auto_accept)
    monkeypatch.setattr(transaction_classification, "propose_categories", proposals)
    rows = [(paid_on, PAID, "170.00", "") for paid_on in payments]
    rows.append(("2026-05-04", "SUPERMARKET", "50.00", ""))
    closing = Decimal("950.00") - Decimal("170.00") * len(payments)
    bank = await _statement(client, books["bank"], "bank", "1000.00", str(closing), rows)
    return bank, loan, persons


async def _loan_books(client: AsyncClient) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Bank balance, loan debt, income and expense."""
    balances = await _balances(client)
    income, expenses, _net = _totals(await _income(client, "2026-05-01", "2026-05-31"))
    return balances["DBS Savings"], balances["Loans Payable (SGD)"], income, expenses


@pytest.mark.uc("UC-29")
@pytest.mark.known_invariant_gap(_IN_TRANSIT, reason=_LEG_REASON)
@pytest.mark.parametrize("auto_accept", [True, False], ids=["approved after the parse", "bulk approval"])
async def test_a_persons_booking_does_not_hold_the_rest_of_the_statement(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, auto_accept: bool
) -> None:
    bank, _loan, persons = await _loan_payments_after_the_person_booked_the_receipt(
        client, monkeypatch, auto_accept=auto_accept, payments=["2026-05-20"]
    )
    if not auto_accept:
        await _approve_filled(client, bank)

    review = await _get(client, f"/statements/{bank}/review")
    assert review["status"] == "approved", review.get("validation_error")
    # Both bank rows left the account. The loan holds only what the person booked, and that entry stayed.
    assert await _loan_books(client) == _by_hand("780.00", "-170.00", "170.00", "50.00")
    assert persons <= await _journal(client)


@pytest.mark.uc("UC-29")
@pytest.mark.known_invariant_gap(_IN_TRANSIT, reason=_LEG_REASON)
async def test_a_persons_booking_is_in_the_way_of_one_payment_only(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two payments of 170.00 and one receipt: the second payment is booked against the loan as usual."""
    bank, _loan, persons = await _loan_payments_after_the_person_booked_the_receipt(
        client, monkeypatch, auto_accept=True, payments=["2026-05-20", "2026-05-22"]
    )

    review = await _get(client, f"/statements/{bank}/review")
    assert review["status"] == "approved", review.get("validation_error")
    assert await _loan_books(client) == _by_hand("610.00", "-340.00", "170.00", "50.00")
    assert persons <= await _journal(client)


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("auto_accept", [True, False], ids=["approved after the parse", "bulk approval"])
async def test_a_row_that_cannot_wait_in_processing_still_does_not_hold_the_statement(
    client: AsyncClient, db: AsyncSession, test_user: User, monkeypatch: pytest.MonkeyPatch, auto_accept: bool
) -> None:
    """Processing is held in another currency, so no leg can be posted. A held statement is worse than the double."""
    db.add(
        Account(
            user_id=test_user.id,
            name="Processing",
            code=PROCESSING_ACCOUNT_CODE,
            type=AccountType.ASSET,
            currency="USD",
            is_system=True,
        )
    )
    await db.commit()
    bank, _loan, persons = await _loan_payments_after_the_person_booked_the_receipt(
        client, monkeypatch, auto_accept=auto_accept, payments=["2026-05-20"]
    )
    if not auto_accept:
        await _approve_filled(client, bank)

    review = await _get(client, f"/statements/{bank}/review")
    assert review["status"] == "approved", review.get("validation_error")
    # The payment is booked against the loan, beside the person's entry: the loan holds the 170.00 twice.
    assert await _loan_books(client) == _by_hand("780.00", "-340.00", "170.00", "50.00")
    assert persons <= await _journal(client)
