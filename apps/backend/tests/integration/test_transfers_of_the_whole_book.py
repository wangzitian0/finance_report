"""Where transferred money went, worked out by hand for a small book and read from the reports.

The answer needs every account, so each journey uploads statements that change the answer for a row of another one.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import permutations

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import _approve_if_waiting, _flows, _post
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _money, _upload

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
        [row] = (await _get(client, f"/statements/{statement}/review"))["transactions"]
        named = await client.post(
            f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions",
            json={"intent": "card_repayment", "counter_account_id": card, "rationale": "The card this payment paid"},
        )
        assert named.status_code == 200, named.text
        await _approve_if_waiting(client, statement)

    async def books() -> tuple:
        balances = await _balances(client)
        return balances["DBS Savings"], balances["Citi Card"], await _in_transit(client), await _flows(client)

    by_hand = (Decimal("800.00"), Decimal("0.00"), Decimal("0.00"), _money("0.00", "0.00", "0.00"))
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
