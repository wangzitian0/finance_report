"""Where transferred money went, worked out by hand for a small book and read from the reports.

The answer needs every account, so each journey uploads statements that change the answer for a row of another one.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from itertools import permutations
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.pricing.orm.market_data import FxRate
from src.reconciliation import CategoryProposal
from src.reconciliation.extension import transaction_classification
from src.reconciliation.orm.classification import TransactionClassification
from tests.integration.test_core_journeys_books import _approve_if_waiting, _flows, _post
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_user_case_journeys import (
    _account,
    _balances,
    _bank_csv,
    _cash_sections,
    _get,
    _money,
    _upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-27")]

CATEGORIES = {
    "TRANSFER TO OCBC": "TRANSFER",
    "INWARD CREDIT": "OTHER_INCOME",
    "CARD PAYMENT": "CARD_REPAYMENT",
    "WIRE TO SOMEONE": "TRANSFER",
    "CHEQUE 000123": "OTHER_EXPENSE",
    "HAWKER": "DINING",
}
MARCH = ("2026-03-01", "2026-03-31")
SENT = ("2026-03-05", "TRANSFER TO OCBC", "500.00", "")
RECEIVED = ("2026-03-06", "INWARD CREDIT", "", "500.00")


async def _in_transit(client: AsyncClient) -> Decimal:
    return Decimal((await _get(client, "/reconciliation/transfers/summary"))["current_balance"])


async def _upload_dbs(client: AsyncClient) -> None:
    rows = [
        SENT,
        # The bill of the card starts two days later, so what it says was owed already counts this payment.
        ("2026-03-08", "CARD PAYMENT", "45.00", ""),
        ("2026-03-12", "CHEQUE 000123", "200.00", ""),
        ("2026-03-20", "WIRE TO SOMEONE", "70.00", ""),
    ]
    account = await _account(client, "DBS Savings", "ASSET")
    await _post(client, "dbs.csv", _bank_csv(*MARCH, "1000.00", "185.00", rows), "DBS", account)


async def _upload_ocbc(client: AsyncClient) -> None:
    account = await _account(client, "OCBC Savings", "ASSET")
    await _post(client, "ocbc.csv", _bank_csv(*MARCH, "200.00", "700.00", [RECEIVED]), "OCBC", account)


async def _upload_card(client: AsyncClient) -> None:
    account = await _account(client, "Citi Card", "LIABILITY")
    bill = _bank_csv("2026-03-10", "2026-04-09", "155.00", "185.00", [("2026-03-15", "HAWKER", "30.00", "")])
    await _post(client, "card.csv", bill, "Citi", account)


@pytest.mark.parametrize("order", permutations(("dbs", "ocbc", "card")), ids="-".join)
async def test_every_upload_order_gives_the_same_books(client: AsyncClient, model_names_rows, order) -> None:
    model_names_rows(CATEGORIES)
    upload = {"dbs": _upload_dbs, "ocbc": _upload_ocbc, "card": _upload_card}

    for name in order:
        await upload[name](client)

    # Spent: the cheque, the wire and the meal. The money to OCBC and to the card stayed with the user.
    assert await _flows(client) == _money("0.00", "300.00", "-300.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-04-30")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("885.00"),
        Decimal("185.00"),
    )
    assert await _in_transit(client) == Decimal("0.00")


async def test_a_deleted_statement_takes_its_side_of_the_transfer_with_it_and_brings_it_back(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    dbs = await _account(client, "DBS Savings", "ASSET")
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    await _post(client, "dbs.csv", _bank_csv(*MARCH, "1000.00", "500.00", [SENT]), "DBS", dbs)
    received = await _upload(
        client, "ocbc.csv", _bank_csv(*MARCH, "200.00", "700.00", [RECEIVED]), "OCBC", account_id=ocbc
    )
    await _approve_if_waiting(client, received)
    assert await _flows(client) == _money("0.00", "0.00", "0.00")

    for again in ("2026-03-30", "2026-03-29"):
        assert (await client.delete(f"/statements/{received}")).status_code == 204
        assert await _flows(client) == _money("0.00", "500.00", "-500.00")

        export = _bank_csv("2026-03-01", again, "200.00", "700.00", [RECEIVED])
        received = await _upload(client, f"ocbc-{again}.csv", export, "OCBC", account_id=ocbc)
        await _approve_if_waiting(client, received)
        assert await _flows(client) == _money("0.00", "0.00", "0.00")
        assert await _in_transit(client) == Decimal("0.00")


async def _entry(client: AsyncClient, memo: str) -> dict:
    entries = (await _get(client, "/journal-entries?limit=100"))["items"]
    [entry] = [e for e in entries if e["memo"].startswith(memo) and e["status"] != "void"]
    return entry


@pytest.mark.parametrize("other_side_shows", [False, True])
async def test_a_guess_that_a_deposit_is_a_transfer_needs_its_other_side(
    client: AsyncClient, model_names_rows, other_side_shows: bool
) -> None:
    """The row says only "deposit". Another account starts the day before, so its first balance could hold the money."""
    model_names_rows({"DEPOSIT": "TRANSFER", "WITHDRAWAL": "TRANSFER"}, confidence=80)
    dbs = await _account(client, "DBS Savings", "ASSET")
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    sent = [("2026-03-02", "WITHDRAWAL", "323.00" if other_side_shows else "80.00", "")]
    closing = "677.00" if other_side_shows else "920.00"
    await _post(client, "ocbc.csv", _bank_csv(*MARCH, "1000.00", closing, sent), "OCBC", ocbc)
    deposit = _bank_csv(*MARCH, "100.00", "423.00", [("2026-03-02", "DEPOSIT", "", "323.00")])
    await _post(client, "dbs.csv", deposit, "DBS", dbs)

    by_hand = _money("0.00", "0.00", "0.00") if other_side_shows else _money("323.00", "80.00", "243.00")
    assert await _flows(client) == by_hand
    assert await _in_transit(client) == Decimal("0.00")


async def _a_dollar_is_worth_1_35(db: AsyncSession) -> None:
    days = (date(2026, 1, 1) + timedelta(days=n) for n in range(200))
    db.add_all(
        FxRate(base_currency="USD", quote_currency="SGD", rate=Decimal("1.35"), rate_date=day, source="test")
        for day in days
    )
    await db.commit()


async def test_an_exchange_whose_one_side_comes_back_is_an_exchange(
    client: AsyncClient, db: AsyncSession, model_names_rows
) -> None:
    """680.00 left for 500.00 US dollars, worth 675.00. The dollar statement is deleted and exported again."""
    await _a_dollar_is_worth_1_35(db)
    model_names_rows({"FX OUT": "TRANSFER", "FX IN": "TRANSFER"})
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    await _post(
        client,
        "ocbc.csv",
        _bank_csv(*MARCH, "1000.00", "320.00", [("2026-03-03", "FX OUT", "680.00", "")]),
        "OCBC",
        ocbc,
    )
    opened = await client.post("/accounts", json={"name": "Citi Dollars", "type": "ASSET", "currency": "USD"})
    dollars = _bank_csv(*MARCH, "100.00", "600.00", [("2026-03-05", "FX IN", "", "500.00")]).replace(b"SGD,", b"USD,")

    for export in (dollars, dollars.replace(b"\n", b"\r\n")):
        statement = await _upload(client, "citi.csv", export, "Citi", account_id=opened.json()["id"])
        await _approve_if_waiting(client, statement)
        assert await _flows(client) == _money("0.00", "5.00", "-5.00")
        assert await _in_transit(client) == Decimal("0.00")
        assert (await client.delete(f"/statements/{statement}")).status_code == 204
        assert await _flows(client) == _money("0.00", "680.00", "-680.00")


async def test_the_first_statement_may_be_in_another_currency_than_the_reports(
    client: AsyncClient, db: AsyncSession, model_names_rows
) -> None:
    """The dollars left the Singapore account in February, so the first balance of its March statement is after that."""
    await _a_dollar_is_worth_1_35(db)
    model_names_rows({"FX IN": "TRANSFER", "HAWKER": "DINING"})
    opened = await client.post("/accounts", json={"name": "Citi Dollars", "type": "ASSET", "currency": "USD"})
    dollars = _bank_csv(*MARCH, "100.00", "600.00", [("2026-03-02", "FX IN", "", "500.00")]).replace(b"SGD,", b"USD,")
    await _post(client, "citi.csv", dollars, "Citi", opened.json()["id"])
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    lunch = _bank_csv(*MARCH, "1000.00", "998.00", [("2026-03-10", "HAWKER", "2.00", "")])
    await _post(client, "ocbc.csv", lunch, "OCBC", ocbc)

    assert await _flows(client) == _money("0.00", "2.00", "-2.00")
    assert await _in_transit(client) == Decimal("0.00")


async def test_a_salary_and_a_rent_of_equal_value_are_no_exchange(
    client: AsyncClient, db: AsyncSession, model_names_rows
) -> None:
    """500.00 US dollars are worth the 675.00 of the rent on that day. By hand: 675.00 came in and 675.00 went out."""
    await _a_dollar_is_worth_1_35(db)
    model_names_rows({"RENT MARCH": "HOUSING", "ACME PAYROLL": "SALARY"})
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    rent = _bank_csv(*MARCH, "1000.00", "325.00", [("2026-03-03", "RENT MARCH", "675.00", "")])
    await _post(client, "ocbc.csv", rent, "OCBC", ocbc)
    opened = await client.post("/accounts", json={"name": "Citi Dollars", "type": "ASSET", "currency": "USD"})
    salary = _bank_csv(*MARCH, "100.00", "600.00", [("2026-03-03", "ACME PAYROLL", "", "500.00")])
    await _post(client, "citi.csv", salary.replace(b"SGD,", b"USD,"), "Citi", opened.json()["id"])

    assert await _flows(client) == _money("675.00", "675.00", "0.00")


@pytest.mark.parametrize("dollars_first", [False, True])
@pytest.mark.parametrize(("sent_in", "sent", "spent"), [("USD", "500.00", "0.00"), ("SGD", "680.00", "5.00")])
async def test_two_guessed_sides_meet_in_any_currency(
    client: AsyncClient, db: AsyncSession, model_names_rows, sent_in: str, sent: str, spent: str, dollars_first: bool
) -> None:
    """500.00 US dollars come in, worth 675.00. They left another account as dollars, or as 680.00 at the bank's rate."""
    await _a_dollar_is_worth_1_35(db)
    model_names_rows({"FUNDS OUT": "TRANSFER", "FUNDS IN": "TRANSFER"}, confidence=60)
    uploads = [
        ("OCBC", sent_in, "1000.00", f"{Decimal(1000) - Decimal(sent)}", ("2026-03-03", "FUNDS OUT", sent, "")),
        ("DBS", "USD", "100.00", "600.00", ("2026-03-05", "FUNDS IN", "", "500.00")),
    ]
    for bank, currency, opening, closing, row in reversed(uploads) if dollars_first else uploads:
        opened = await client.post(
            "/accounts", json={"name": f"{bank} {currency}", "type": "ASSET", "currency": currency}
        )
        assert opened.status_code == 201, opened.text
        export = _bank_csv(*MARCH, opening, closing, [row]).replace(b"SGD,", f"{currency},".encode())
        await _post(client, f"{bank}.csv", export, bank, opened.json()["id"])

    assert await _flows(client) == _money("0.00", spent, f"{-Decimal(spent)}")
    assert await _in_transit(client) == Decimal("0.00")


@pytest.mark.parametrize("a_person", ["accepts-the-suggestion", "confirms-the-booked-row", "does-nothing"])
async def test_only_a_person_who_accepts_a_guess_makes_it_a_transfer(
    client: AsyncClient, db: AsyncSession, monkeypatch, a_person: str
) -> None:
    """The model is not sure of the wire. A person who decides before anything posts has turned the setting off."""
    if a_person == "accepts-the-suggestion":
        waits = await client.patch("/users/me/settings", json={"auto_accept_ai_suggestions": False})
        assert waits.status_code == 200, waits.text
    answers = {
        "WIRE": ("TRANSFER", 60),
        "CHEQUE": ("OTHER_EXPENSE", 30),
        "HAWKER": ("DINING", 95),
        "INWARD WIRE": ("TRANSFER", 95),
    }

    async def proposals(rows, _policy):
        return [
            CategoryProposal(category=answers[r.description][0], confidence=answers[r.description][1]) for r in rows
        ]

    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(transaction_classification, "propose_categories", proposals)
    lunch = [("2026-02-10", "HAWKER", "2.00", "")]
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    february = _bank_csv("2026-02-01", "2026-02-28", "10.00", "8.00", lunch)
    await _post(client, "ocbc.csv", february, "OCBC", ocbc)

    dbs = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-03-20", "WIRE", "70.00", ""), ("2026-03-21", "CHEQUE", "1.00", "")]
    export = _bank_csv(*MARCH, "1000.00", "929.00", rows)
    statement = await _upload(client, "dbs.csv", export, "DBS", account_id=dbs)
    review = await _get(client, f"/statements/{statement}/review")
    [wire] = [row for row in review["transactions"] if row["description"] == "WIRE"]
    if a_person == "accepts-the-suggestion":
        suggestion = await db.scalar(
            select(TransactionClassification.id).where(TransactionClassification.atomic_txn_id == UUID(wire["id"]))
        )
        accepted = await client.post(
            "/statements/classification-feedback", json={"suggestion_id": str(suggestion), "action": "accept"}
        )
        assert accepted.status_code == 201, accepted.text
    await _approve_if_waiting(client, statement)
    if a_person == "confirms-the-booked-row":
        assert review["status"] == "approved"
        confirmed = await client.post(
            "/statements/corrections", json={"transaction_id": wire["id"], "corrected_category": "TRANSFER"}
        )
        assert confirmed.status_code == 201, confirmed.text
    spent, on_its_way = ("73.00", "0.00") if a_person == "does-nothing" else ("3.00", "70.00")
    assert await _flows(client) == _money("0.00", spent, f"-{spent}")
    assert await _in_transit(client) == Decimal(on_its_way)

    # The same rows in a new export: what Auto-Fill took is still nobody's choice.
    assert (await client.delete(f"/statements/{statement}")).status_code == 204
    again = await _upload(client, "again.csv", export.replace(b"\n", b"\r\n"), "DBS", account_id=dbs)
    await _approve_if_waiting(client, again)
    assert await _flows(client) == _money("0.00", spent, f"-{spent}")
    assert await _in_transit(client) == Decimal(on_its_way)

    arrived = _bank_csv(*MARCH, "8.00", "78.00", [("2026-03-23", "INWARD WIRE", "", "70.00")])
    await _post(client, "ocbc-march.csv", arrived, "OCBC", ocbc)
    assert await _flows(client) == _money("0.00", "3.00", "-3.00")
    assert await _in_transit(client) == Decimal("0.00")


async def test_a_person_who_says_it_is_a_transfer_keeps_it_out_of_spending(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    await _upload_ocbc(client)
    dbs = await _account(client, "DBS Savings", "ASSET")
    wire = ("2026-03-20", "WIRE TO SOMEONE", "70.00", "")
    statement = await _upload(client, "dbs.csv", _bank_csv(*MARCH, "1000.00", "930.00", [wire]), "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    assert await _flows(client) == _money("500.00", "70.00", "430.00")

    [row] = (await _get(client, f"/statements/{statement}/review"))["transactions"]
    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "TRANSFER"}
    )
    assert corrected.status_code == 201, corrected.text

    assert await _flows(client) == _money("500.00", "0.00", "500.00")
    assert await _in_transit(client) == Decimal("70.00")

    wallet = await _account(client, "Wallet", "ASSET")
    arrived = _bank_csv(*MARCH, "0.00", "70.00", [("2026-03-21", "INWARD CREDIT", "", "70.00")])
    await _post(client, "wallet.csv", arrived, "Citi", wallet)
    assert await _flows(client) == _money("500.00", "0.00", "500.00")
    assert await _in_transit(client) == Decimal("0.00")


async def test_a_settlement_that_a_person_voided_stays_void_until_the_other_side_shows(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    dbs = await _account(client, "DBS Savings", "ASSET")
    await _post(client, "dbs.csv", _bank_csv(*MARCH, "1000.00", "500.00", [SENT]), "DBS", dbs)
    settlement = await _entry(client, "No other side in the books")
    voided = await client.post(f"/journal-entries/{settlement['id']}/voidings", json={"reason": "It is on its way"})
    assert voided.status_code == 200, voided.text

    await _upload_card(client)

    assert await _flows(client) == _money("0.00", "30.00", "-30.00")
    assert await _in_transit(client) == Decimal("500.00")

    await _upload_ocbc(client)
    assert await _flows(client) == _money("0.00", "30.00", "-30.00")
    assert await _in_transit(client) == Decimal("0.00")


async def _correct(client: AsyncClient, statement: str, category: str) -> str:
    [row] = (await _get(client, f"/statements/{statement}/review"))["transactions"]
    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": category}
    )
    assert corrected.status_code == 201, corrected.text
    return row["id"]


async def test_a_person_who_calls_a_row_other_spending_keeps_it_spent(client: AsyncClient, model_names_rows) -> None:
    """The cheque and the money that came in agree by chance, until the person looks at the cheque."""
    model_names_rows(CATEGORIES)
    await _upload_ocbc(client)
    dbs = await _account(client, "DBS Savings", "ASSET")
    cheque = ("2026-03-05", "CHEQUE 000123", "500.00", "")
    export = _bank_csv(*MARCH, "1000.00", "500.00", [cheque])
    statement = await _upload(client, "dbs.csv", export, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    assert await _flows(client) == _money("0.00", "0.00", "0.00")

    await _correct(client, statement, "OTHER_EXPENSE")
    assert await _flows(client) == _money("500.00", "500.00", "0.00")


async def test_other_spending_that_a_person_booked_by_hand_stays_spent(client: AsyncClient, model_names_rows) -> None:
    """The model does not answer for the cheque, so the person books it. Money of the same amount came in by chance."""
    model_names_rows({"INWARD CREDIT": "OTHER_INCOME"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    cheques = await _account(client, "Cheques", "EXPENSE")
    cheque = ("2026-03-05", "CHEQUE 000123", "500.00", "")
    export = _bank_csv(*MARCH, "1000.00", "500.00", [cheque])
    statement = await _upload(client, "dbs.csv", export, "DBS", account_id=dbs)
    await _name(client, statement, intent="expense", counter_account_id=cheques, category="OTHER_EXPENSE")

    await _upload_ocbc(client)

    assert await _flows(client) == _money("500.00", "500.00", "0.00")


async def test_a_default_that_nobody_chose_still_meets_its_other_side_after_a_new_upload(
    client: AsyncClient, model_names_rows
) -> None:
    """The model is unsure, so each approval fills in the default. Then one statement is removed and uploaded again."""
    model_names_rows({"TRANSFER TO OCBC": "OTHER_EXPENSE", "INWARD CREDIT": "OTHER_INCOME"}, confidence=30)
    await _upload_ocbc(client)
    dbs = await _account(client, "DBS Savings", "ASSET")
    export = _bank_csv(*MARCH, "1000.00", "500.00", [SENT])
    statement = await _upload(client, "dbs.csv", export, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    assert await _flows(client) == _money("0.00", "0.00", "0.00")

    assert (await client.delete(f"/statements/{statement}")).status_code == 204
    # The same rows in another file: line ends of another system.
    await _post(client, "dbs-again.csv", export.replace(b"\n", b"\r\n"), "DBS", dbs)
    assert await _flows(client) == _money("0.00", "0.00", "0.00")


async def test_another_base_currency_does_not_keep_the_settlement_of_a_deleted_statement(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows(CATEGORIES)
    await _upload_card(client)
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    meal = _bank_csv(*MARCH, "200.00", "190.00", [("2026-03-25", "HAWKER", "10.00", "")])
    await _post(client, "ocbc.csv", meal, "OCBC", ocbc)
    dbs = await _account(client, "DBS Savings", "ASSET")
    wire = _bank_csv(*MARCH, "1000.00", "930.00", [("2026-03-20", "WIRE TO SOMEONE", "70.00", "")])
    statement = await _upload(client, "dbs.csv", wire, "DBS", account_id=dbs)
    await _approve_if_waiting(client, statement)
    assert await _flows(client) == _money("0.00", "110.00", "-110.00")

    async def report_in(currency: str) -> None:
        changed = await client.put("/users/me/settings/base-currency", json={"base_currency": currency})
        assert changed.status_code == 200, changed.text

    await report_in("USD")
    assert (await client.delete(f"/statements/{statement}")).status_code == 204
    await report_in("SGD")
    assert await _flows(client) == _money("0.00", "40.00", "-40.00")
    assert await _in_transit(client) == Decimal("0.00")


async def _name(client: AsyncClient, statement: str, **decision) -> None:
    [row] = (await _get(client, f"/statements/{statement}/review"))["transactions"]
    named = await client.post(
        f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions",
        json={"rationale": "The person knows"} | decision,
    )
    assert named.status_code == 200, named.text
    await _approve_if_waiting(client, statement)


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("payment_first", [True, False], ids=["the payment first", "the bill first"])
async def test_a_named_payment_between_two_bills_is_not_taken_for_a_gap(
    client: AsyncClient, model_places_nothing, payment_first: bool
) -> None:
    """The bank shows the payment on a day that no bill covers, and the next bill lists it two days later."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    march = _bank_csv(*MARCH, "100.00", "200.00", [("2026-03-10", "SHOP", "100.00", "")])
    await _post(client, "march.csv", march, "Citi", card)

    async def next_bill() -> None:
        listed = [("2026-04-03", "PAYMENT RECEIVED", "", "200.00")]
        await _post(client, "april.csv", _bank_csv("2026-04-03", "2026-04-30", "200.00", "0.00", listed), "Citi", card)

    async def payment() -> None:
        paid = [("2026-04-01", "CITI BILL", "200.00", "")]
        export = _bank_csv("2026-04-01", "2026-04-30", "1000.00", "800.00", paid)
        statement = await _upload(client, "bank.csv", export, "DBS", account_id=dbs)
        await _name(client, statement, intent="card_repayment", counter_account_id=card)

    for step in (payment, next_bill) if payment_first else (next_bill, payment):
        await step()

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("800.00"), Decimal("0.00"))
    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert await _in_transit(client) == Decimal("0.00")


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize(
    "voids_the_pair",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.known_invariant_gap(
                "processing_not_cleared: -200.00 SGD is still in transit",
                reason="The person says that the two rows are not one payment, so the money stays open until they name it.",
            ),
        ),
    ],
)
async def test_the_card_owes_what_its_bill_says_after_a_person_changed_how_the_payment_is_booked(
    client: AsyncClient, model_names_rows, voids_the_pair: bool
) -> None:
    """The bank paid on a day between two bills. The model first took the row on the second bill for a refund."""
    model_names_rows({"SHOP": "SHOPPING", "PAYMENT RECEIVED": "REFUND"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    march = _bank_csv(*MARCH, "100.00", "300.00", [("2026-03-10", "SHOP", "200.00", "")])
    await _post(client, "march.csv", march, "Citi", card)
    export = _bank_csv("2026-04-01", "2026-04-30", "1000.00", "800.00", [("2026-04-02", "MY CARD", "200.00", "")])
    bank = await _upload(client, "bank.csv", export, "DBS", account_id=dbs)
    await _name(client, bank, intent="card_repayment", counter_account_id=card)
    listed = [("2026-04-05", "PAYMENT RECEIVED", "", "200.00")]
    april = _bank_csv("2026-04-05", "2026-04-30", "300.00", "100.00", listed)
    bill = await _upload(client, "april.csv", april, "Citi", account_id=card)
    await _approve_if_waiting(client, bill)

    await _correct(client, bill, "CARD_REPAYMENT")
    assert (await _balances(client))["Citi Card"] == Decimal("100.00")
    assert await _flows(client) == _money("0.00", "200.00", "-200.00")

    if not voids_the_pair:
        return
    settlement = await _entry(client, "Between own accounts")
    voided = await client.post(f"/journal-entries/{settlement['id']}/voidings", json={"reason": "Not the same money"})
    assert voided.status_code == 200, voided.text
    assert (await _balances(client))["Citi Card"] == Decimal("100.00")


@pytest.mark.uc("UC-29")
async def test_a_person_can_name_the_card_after_they_called_the_payment_other_spending(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows({"CITI BILL": "DINING", "PAYMENT RECEIVED": "OTHER_INCOME"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    listed = [("2026-04-03", "PAYMENT RECEIVED", "", "200.00")]
    await _post(client, "bill.csv", _bank_csv("2026-04-01", "2026-04-30", "200.00", "0.00", listed), "Citi", card)
    export = _bank_csv("2026-04-01", "2026-04-30", "1000.00", "800.00", [("2026-04-02", "CITI BILL", "200.00", "")])
    bank = await _upload(client, "bank.csv", export, "DBS", account_id=dbs)
    await _approve_if_waiting(client, bank)

    row = await _correct(client, bank, "OTHER_EXPENSE")
    assert await _flows(client) == _money("200.00", "200.00", "0.00")
    booked = await _entry(client, "CITI BILL")
    voided = await client.post(f"/journal-entries/{booked['id']}/voidings", json={"reason": "It paid the card"})
    assert voided.status_code == 200, voided.text
    decision = {"intent": "card_repayment", "counter_account_id": card, "rationale": "It paid the card"}
    named = await client.post(f"/reconciliation/unmatched/{row}/reviewed-dispositions", json=decision)
    assert named.status_code == 200, named.text

    assert (await _balances(client))["Citi Card"] == Decimal("0.00")
    assert await _flows(client) == _money("0.00", "0.00", "0.00")


@pytest.mark.uc("UC-29")
async def test_a_payment_with_a_fee_meets_only_the_part_that_reached_the_card(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows({"PAYMENT": "OTHER_INCOME", "REFUND": "OTHER_INCOME"})
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    fees = await _account(client, "Bank Fees", "EXPENSE")
    listed = [("2026-04-06", "PAYMENT", "", "200.00"), ("2026-04-08", "REFUND", "", "300.00")]
    await _post(client, "card.csv", _bank_csv("2026-04-01", "2026-04-30", "500.00", "0.00", listed), "Citi", card)
    paid = [("2026-04-05", "PAY CARD PLUS FEE", "300.00", "")]
    export = _bank_csv("2026-04-01", "2026-04-30", "1000.00", "700.00", paid)
    statement = await _upload(client, "bank.csv", export, "DBS", account_id=dbs)
    await _name(
        client,
        statement,
        legs=[
            {"account_id": card, "intent": "card_repayment", "amount": "200.00"},
            {"account_id": fees, "intent": "expense", "amount": "100.00", "category": "FEES"},
        ],
    )

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("700.00"), Decimal("0.00"))
    assert await _flows(client) == _money("300.00", "100.00", "200.00")


@pytest.mark.uc("UC-29")
@pytest.mark.parametrize("bill_first", [True, False], ids=["the bill first", "the payment first"])
async def test_a_payment_on_a_card_that_the_person_named_is_booked_once(
    client: AsyncClient, model_places_nothing, bill_first: bool
) -> None:
    """The person says which card the bank row paid, and the bill of that card lists the payment two days later."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")

    async def upload_bill(text: str) -> str:
        bill = _bank_csv("2026-04-01", "2026-04-30", "200.00", "0.00", [("2026-04-07", text, "", "200.00")])
        statement = await _upload(client, "card.csv", bill, "Citi", account_id=card)
        await _approve_if_waiting(client, statement)
        return statement

    async def pay_the_named_card() -> None:
        paid = [("2026-04-05", "CITI CARD BILL", "200.00", "")]
        export = _bank_csv("2026-04-01", "2026-04-30", "1000.00", "800.00", paid)
        statement = await _upload(client, "bank.csv", export, "DBS", account_id=dbs)
        await _name(client, statement, intent="card_repayment", counter_account_id=card)

    async def books() -> tuple:
        balances = await _balances(client)
        return (
            (balances["DBS Savings"], balances["Citi Card"], await _in_transit(client)),
            await _flows(client),
            await _cash_sections(client, "2026-04-01", "2026-04-30"),
        )

    # It paid back a debt, so the cash went to financing.
    by_hand = (_money("800.00", "0.00", "0.00"), _money("0.00", "0.00", "0.00"), _money("0.00", "0.00", "-200.00"))
    if bill_first:
        bill = await upload_bill("PAYMENT RECEIVED")
        await pay_the_named_card()
    else:
        await pay_the_named_card()
        bill = await upload_bill("PAYMENT RECEIVED")
    assert await books() == by_hand

    assert (await client.delete(f"/statements/{bill}")).status_code == 204
    await upload_bill("PAYMENT RECEIVED WITH THANKS")
    assert await books() == by_hand
