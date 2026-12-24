"""A row that names an account with its own statement waits in Processing for that statement's row (#3509).

The rule acts only when a new entry is posted. No approval changes an entry that is already posted: where the books
were written before the other statement was approved, they are the same as before this rule.
"""

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from src.config import settings
from src.pricing.orm.market_data import FxRate
from src.reconciliation.extension import transaction_classification
from src.reconciliation.extension.transaction_classification import CategoryProposal
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids
from tests.integration.test_user_case_journeys import (
    _BANK_HEADER,
    _account,
    _approve,
    _balances,
    _bank_csv,
    _get,
    _income,
    _totals,
    _upload,
)

pytestmark = pytest.mark.integration

PAID = "CITI CARD PAYMENT"
RECEIVED = "PAYMENT RECEIVED - THANK YOU"
SPENT = "SUPERMARKET"
CARD_ROWS = [("2026-05-04", SPENT, "200.00", ""), ("2026-05-20", RECEIVED, "", "170.00")]


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", False)


def _model(monkeypatch, categories: dict[str, str], confidence: int = 95) -> None:
    """The model names the category of each description that it knows, and places no other row."""
    monkeypatch.setattr(settings, "enable_ai_classification", True)

    async def proposals(rows, _policy):
        return [
            CategoryProposal(category=categories[row.description], confidence=confidence)
            if row.description in categories
            else CategoryProposal(category="UNCLASSIFIED", confidence=0)
            for row in rows
        ]

    monkeypatch.setattr(transaction_classification, "propose_categories", proposals)


async def _statement(client, account, name, opening, closing, rows, start="2026-05-01", end="2026-05-31"):
    return await _upload(
        client, f"{name}.csv", _bank_csv(start, end, opening, closing, rows), "DBS", account_id=account
    )


async def _rows(client: AsyncClient, statement: str) -> list[dict]:
    return (await _get(client, f"/statements/{statement}/review"))["transactions"]


async def _decide(client, statement, description, intent, counter):
    [row] = [r for r in await _rows(client, statement) if r["description"] == description]
    return await client.post(
        f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions",
        json={"intent": intent, "counter_account_id": counter, "rationale": "Statement review"},
    )


async def _fill(client, statement):
    """Approve with defaults, unless the statement approved itself when it was uploaded."""
    if (await _get(client, f"/statements/{statement}/review"))["status"] == "approved":
        return None
    return await _approve(client, statement, auto_fill_default_categories=True)


async def _books(client: AsyncClient) -> dict[str, str]:
    """Every account with a balance, and what waits in Processing."""
    held = {name: f"{amount:.2f}" for name, amount in (await _balances(client)).items() if amount}
    waiting = (await _get(client, "/reconciliation/transfers/summary"))["current_balance"]
    if Decimal(waiting):
        held["in transit"] = f"{Decimal(waiting):.2f}"
    return held


async def _may(client: AsyncClient) -> tuple[str, str]:
    income, expense, _net = _totals(await _income(client, "2026-05-01", "2026-05-31"))
    return f"{income:.2f}", f"{expense:.2f}"


async def _bank_and_card(client, kind="ASSET"):
    bank = await _account(client, "DBS Savings", kind)
    card = await _account(client, "Citi Card", "LIABILITY")
    paid = await _statement(client, bank, "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")])
    return bank, card, paid


async def test_a_decision_that_names_a_card_with_its_statement_posts_a_leg(client, monkeypatch):
    _model(monkeypatch, {RECEIVED: "CARD_REPAYMENT"})
    _bank, card, paid = await _bank_and_card(client)
    received = await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS)
    await _fill(client, received)

    first = await _decide(client, paid, PAID, "card_repayment", card)
    again = await _decide(client, paid, PAID, "card_repayment", card)

    assert first.status_code == 200, first.text
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"], again.text
    other = await _decide(client, paid, PAID, "investment_purchase", await _account(client, "OCBC", "ASSET"))
    assert other.status_code != 200
    await _fill(client, paid)
    assert await _books(client) == {"DBS Savings": "830.00", "Citi Card": "30.00", "General Expense (SGD)": "200.00"}
    assert await _may(client) == ("0.00", "200.00")


@pytest.mark.known_invariant_gap(
    "processing_not_cleared: 170.00 SGD is still in transit",
    reason="#3509: the card's receipt was filled as income, so no row takes what the bank row left in transit",
)
async def test_a_receipt_that_nothing_read_stays_income_and_the_payment_stays_in_transit(client):
    _bank, card, paid = await _bank_and_card(client)
    received = await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS)
    await _fill(client, received)

    assert (await _decide(client, paid, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, paid)

    books = await _books(client)
    assert (books["DBS Savings"], books["Citi Card"], books["in transit"]) == ("830.00", "30.00", "170.00")
    assert await _may(client) == ("170.00", "200.00")


@pytest.mark.parametrize("fill", [True, False], ids=["filled", "approved"])
async def test_an_approval_that_names_a_loan_with_its_statement_posts_a_leg(client, monkeypatch, fill):
    """The row's category is not a transfer, so approval itself would post it on the loan account."""
    _model(monkeypatch, {"LOAN RECEIPT": "TRANSFER"})
    bank = await _account(client, "DBS Savings", "ASSET")
    loan = await _account(client, "Car Loan", "LIABILITY")
    received = await _statement(
        client, loan, "loan", "-500.00", "-330.00", [("2026-05-20", "LOAN RECEIPT", "", "170.00")]
    )
    await _fill(client, received)
    paid = await _statement(client, bank, "bank", "1000.00", "830.00", [("2026-05-20", "INSTALMENT", "170.00", "")])
    [row] = await _rows(client, paid)
    corrected = await client.post(
        "/statements/corrections",
        json={"transaction_id": row["id"], "corrected_category": "LOAN_PRINCIPAL", "corrected_account_id": loan},
    )
    assert corrected.status_code == 201, corrected.text

    resp = await _approve(client, paid, auto_fill_default_categories=fill)

    assert resp.status_code == 200, resp.text
    books = await _books(client)
    assert (books["DBS Savings"], books["Car Loan"]) == ("830.00", "330.00")
    assert "in transit" not in books


async def test_filling_a_draft_that_names_a_loan_with_its_statement_posts_a_leg(client, monkeypatch):
    """With auto-accept off, the default fill posts the draft, and it names the loan account."""
    settings_resp = await client.patch("/users/me/settings", json={"auto_accept_ai_suggestions": False})
    assert settings_resp.status_code == 200, settings_resp.text
    _model(monkeypatch, {"INSTALMENT": "LOAN_PRINCIPAL", "RECEIVED": "TRANSFER"})
    bank = await _account(client, "DBS Savings", "ASSET")
    april = [("2026-04-20", "INSTALMENT", "170.00", "")]
    await _fill(client, await _statement(client, bank, "apr", "1170.00", "1000.00", april, "2026-04-01", "2026-04-30"))
    [loan] = [a["id"] for a in (await _get(client, "/accounts"))["items"] if a["type"] == "LIABILITY"]
    received = [("2026-05-20", "RECEIVED", "", "170.00")]
    await _fill(client, await _statement(client, loan, "loan", "-500.00", "-330.00", received, "2026-04-01"))
    may = [("2026-05-20", "INSTALMENT", "170.00", "")]

    await _fill(client, await _statement(client, bank, "may", "1000.00", "830.00", may))

    books = await _books(client)
    assert books["DBS Savings"] == "830.00"
    assert "in transit" not in books


async def test_a_voided_payment_that_is_booked_again_pairs_again(client, monkeypatch, db, test_user):
    """The voided leg's pair is broken. It must not keep the receipt's leg from pairing with the new one."""
    _model(monkeypatch, {RECEIVED: "CARD_REPAYMENT"})
    _bank, card, paid = await _bank_and_card(client)
    await _fill(client, await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS))
    first = await _decide(client, paid, PAID, "card_repayment", card)
    assert first.status_code == 200, first.text
    voided = await client.post(f"/journal-entries/{first.json()['id']}/voidings", json={"reason": "not right"})
    assert voided.status_code == 200, voided.text

    again = await _decide(client, paid, PAID, "card_repayment", card)

    assert again.status_code == 200, again.text
    # The stored pair: the summary also counts pairs that it finds by itself.
    user_id = test_user.id
    db.expire_all()
    paired = await paired_transfer_entry_ids(db, user_id=user_id)
    assert str(again.json()["id"]) in {str(entry) for entry in paired} and len(paired) == 2


# The books below are the same as without the rule: the other statement was not approved when the row was posted.


@pytest.mark.parametrize("then", ["nothing", "reject", "delete"])
async def test_a_refused_card_approval_changes_nothing(client, then):
    _bank, card, paid = await _bank_and_card(client)
    assert (await _decide(client, paid, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, paid)
    other = await _statement(client, card, "card", "0.00", "-200.00", [("2026-05-04", SPENT, "200.00", "")])

    refused = await _approve(client, other)
    if then == "reject":
        await client.post(f"/statements/{other}/rejections", json={"notes": "wrong file"})
    if then == "delete":
        assert (await client.delete(f"/statements/{other}")).status_code == 204

    assert refused.status_code == 409, refused.text
    assert await _books(client) == {"DBS Savings": "830.00", "Citi Card": "-170.00"}


async def test_a_card_statement_after_the_payment_leaves_the_payment_as_it_is(client):
    _bank, card, paid = await _bank_and_card(client)
    assert (await _decide(client, paid, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, paid)

    await _fill(client, await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS))

    assert await _books(client) == {
        "DBS Savings": "830.00",
        "Citi Card": "-140.00",
        "General Expense (SGD)": "200.00",
        "General Income (SGD)": "170.00",
    }


@pytest.mark.parametrize(("amount", "ocbc_balance"), [("499.95", "500.00"), ("500.00", "600.00")])
async def test_a_matched_receipt_keeps_its_match(client, amount, ocbc_balance):
    dbs = await _account(client, "DBS Savings", "ASSET")
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    sent = await _statement(client, dbs, "dbs", "1000.00", "500.00", [("2026-05-20", "TO OCBC", "500.00", "")])
    assert (await _decide(client, sent, "TO OCBC", "investment_purchase", ocbc)).status_code == 200
    await _fill(client, sent)
    closing = f"{100 + Decimal(amount):.2f}"
    got = await _statement(client, ocbc, "ocbc", "100.00", closing, [("2026-05-20", "TO OCBC", "", amount)])
    await client.post("/reconciliation/runs", json={})

    await _fill(client, got)

    assert await _books(client) == {"DBS Savings": "500.00", "OCBC Savings": ocbc_balance}


@pytest.mark.parametrize("third", ["card", "none"])
async def test_overlapping_bank_statements_are_booked_as_before(client, third):
    bank, card, first = await _bank_and_card(client)
    assert (await _decide(client, first, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, first)
    overlap = [("2026-05-20", PAID, "170.00", ""), ("2026-05-25", "COFFEE", "10.00", "")]
    second = await _statement(client, bank, "b", "1000.00", "820.00", overlap, "2026-05-20", "2026-05-31")
    await _fill(client, second)
    if third == "card":
        await _fill(client, await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS))

    books = await _books(client)
    # The overlap itself is not this rule's subject: the bank balance is wrong here with and without it.
    assert books["DBS Savings"] == "990.00"
    assert books["Citi Card"] == ("-140.00" if third == "card" else "-170.00")
    assert "in transit" not in books


async def test_two_card_rows_for_one_payment_are_refused_as_before(client):
    _bank, card, paid = await _bank_and_card(client)
    assert (await _decide(client, paid, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, paid)
    split = [("2026-05-20", PAID, "", "100.00"), ("2026-05-20", PAID, "", "70.00")]
    received = await _statement(client, card, "card", "-200.00", "-30.00", split)
    await client.post("/reconciliation/runs", json={})

    refused = await _fill(client, received)

    assert refused.status_code == 409, refused.text
    assert await _books(client) == {
        "DBS Savings": "830.00",
        "Citi Card": "-240.00",
        "General Income (SGD)": "70.00",
    }


async def test_a_payment_before_the_first_card_statement_keeps_its_entry(client):
    bank = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    april = await _statement(
        client, bank, "apr", "1000.00", "830.00", [("2026-04-28", PAID, "170.00", "")], "2026-04-01", "2026-04-30"
    )
    assert (await _decide(client, april, PAID, "card_repayment", card)).status_code == 200
    await _fill(client, april)

    may = await _statement(client, card, "may", "-30.00", "-50.00", [("2026-05-10", SPENT, "20.00", "")])
    refused = await _fill(client, may)

    assert refused.status_code == 400, refused.text
    assert await _books(client) == {"DBS Savings": "830.00", "Citi Card": "-170.00"}


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta -170.00; unclassified cash -170.00, discrepancy 0.00)",
    reason="a hand entry on accounts that have no opening balance, as before this rule",
)
@pytest.mark.parametrize("first", ["bank", "card"])
async def test_a_payment_that_a_person_recorded_by_hand_holds_both_statements(client, first):
    bank, card, paid = await _bank_and_card(client)
    entry = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-05-20",
            "memo": "Paid my card",
            "lines": [
                {"account_id": account, "direction": direction, "amount": "170.00", "currency": "SGD"}
                for account, direction in ((card, "DEBIT"), (bank, "CREDIT"))
            ],
        },
    )
    assert (await client.post(f"/journal-entries/{entry.json()['id']}/postings")).status_code == 200
    received = await _statement(client, card, "card", "0.00", "-30.00", CARD_ROWS)

    for statement in (paid, received) if first == "bank" else (received, paid):
        assert (await _fill(client, statement)).status_code == 409

    assert await _books(client) == {"DBS Savings": "-170.00", "Citi Card": "-170.00"}


@pytest.mark.known_invariant_gap(
    "articulation: statement_net_income_mismatch (delta -18.12)",
    reason="both sides of a foreign-currency payment posted on the card account, as before this rule",
)
async def test_a_foreign_currency_payment_before_the_card_statement_is_unchanged(client, db):
    for day, rate in ((1, "1.30"), (4, "1.30"), (20, "1.35"), (22, "1.40"), (31, "1.40")):
        db.add(
            FxRate(
                base_currency="USD",
                quote_currency="SGD",
                rate=Decimal(rate),
                rate_date=date(2026, 5, day),
                source="test",
            )
        )
    await db.commit()
    ids = []
    for name, kind in (("USD Savings", "ASSET"), ("USD Card", "LIABILITY")):
        resp = await client.post("/accounts", json={"name": name, "type": kind, "currency": "USD"})
        ids.append(resp.json()["id"])
    bank, card = ids
    statements = []
    for account, name, opening, closing, rows in (
        (bank, "bank", "1000.00", "830.00", [("2026-05-20", PAID, "170.00", "")]),
        (card, "card", "0.00", "-30.00", [CARD_ROWS[0], ("2026-05-22", RECEIVED, "", "170.00")]),
    ):
        body = "".join(f"USD,2026-05-01,2026-05-31,{opening},{closing},{d},{m},{o},{i}\n" for d, m, o, i in rows)
        statements.append(
            await _upload(client, f"{name}.csv", (_BANK_HEADER + body).encode(), "DBS", account_id=account)
        )
    assert (await _decide(client, statements[0], PAID, "card_repayment", card)).status_code == 200
    for statement in statements:
        await _fill(client, statement)

    assert await _books(client) == {
        "USD Savings": "830.00",
        "USD Card": "-140.00",
        "General Expense (USD)": "200.00",
        "General Income (USD)": "170.00",
    }
