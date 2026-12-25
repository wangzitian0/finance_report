"""A person uploads files and presses nothing: the reports are there, and they say what nobody is sure of."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import _flows
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _approve, _balances, _bank_csv, _get, _money, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]
MARCH = ("2026-03-01", "2026-03-31")
PACKAGE = "/reports/package?start_date=2026-01-01&end_date=2026-12-31&as_of_date=2026-12-31"
ROWS = [
    ("2026-03-05", "PAY ACME", "", "500.00"),
    # The same meal twice on one day: the balances of the file say that both are real.
    ("2026-03-08", "HAWKER", "50.00", ""),
    ("2026-03-08", "HAWKER", "50.00", ""),
    ("2026-03-09", "XK-4471", "20.00", ""),
]
FILE = _bank_csv(*MARCH, "1000.00", "1380.00", ROWS)


async def _to_confirm(client: AsyncClient, statement: str) -> tuple[list[str], dict | None]:
    """The marked rows of the statement, and what the reports say about them."""
    shown = await _get(client, f"/statements/{statement}/review")
    assert shown["status"] == "approved"
    open_items = {item["code"]: item for item in (await _get(client, PACKAGE))["readiness"]["blockers"]}
    # The account of the best guesses is the product's own: nobody is asked to classify it.
    assert open_items["account_nature_unclassified"]["reason"].endswith(" right lines: DBS.")
    return (
        sorted(row["description"] for row in shown["transactions"] if row["to_confirm"]),
        open_items.get("transactions_to_confirm"),
    )


@pytest.mark.parametrize("unsure", ["it-guesses", "it-says-nothing"])
async def test_a_first_file_with_a_row_that_nobody_is_sure_of(client: AsyncClient, model_names_rows, unsure) -> None:
    model_names_rows(
        {"PAY ACME": "SALARY", "HAWKER": "DINING", "XK-4471": "SHOPPING" if unsure == "it-guesses" else None},
        unsure_of={"XK-4471"},
    )

    statement = await _upload(client, "dbs.csv", FILE, "DBS")

    assert await _flows(client) == _money("500.00", "120.00", "380.00")
    assert (await _balances(client))["DBS"] == Decimal("1380.00")
    marked, open_item = await _to_confirm(client, statement)
    assert marked == ["XK-4471"]
    assert open_item is not None
    assert (open_item["count"], open_item["action_href"]) == (1, f"/statements/{statement}")
    assert "XK-4471 (20.00 SGD)" in open_item["reason"]


async def test_the_mark_goes_when_a_person_decides(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING", "XK-4471": "SHOPPING"}, unsure_of={"XK-4471"})
    statement = await _upload(client, "dbs.csv", FILE, "DBS")
    [row] = [
        row for row in (await _get(client, f"/statements/{statement}/review"))["transactions"] if row["to_confirm"]
    ]

    named = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "SHOPPING"}
    )

    assert named.status_code == 201, named.text
    assert await _to_confirm(client, statement) == ([], None)
    assert await _flows(client) == _money("500.00", "120.00", "380.00")


async def _name(client: AsyncClient, row_id: str, account_id: str, **answer) -> None:
    named = await client.post(
        f"/reconciliation/unmatched/{row_id}/reviewed-dispositions",
        json={"counter_account_id": account_id, "rationale": "Statement review", **answer},
    )
    assert named.status_code == 200, named.text


@pytest.mark.parametrize("unsure", [True, False], ids=["to-confirm", "the-model-is-sure"])
async def test_a_person_names_the_card_that_a_booked_row_paid(client: AsyncClient, model_names_rows, unsure) -> None:
    """The bank file is in the books before anybody could say so, and no file lists the card yet."""
    model_names_rows(
        {"PAY ACME": "SALARY", "HAWKER": "DINING", "XK-4471": "CARD_REPAYMENT", "THANK YOU": "CARD_REPAYMENT"},
        unsure_of={"XK-4471"} if unsure else (),
    )
    statement = await _upload(client, "dbs.csv", FILE, "DBS")
    [row] = [
        row
        for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]
        if row["description"] == "XK-4471"
    ]
    card = await _account(client, "Citi Card", "LIABILITY")
    shop = await _account(client, "Shopping", "EXPENSE")

    for _ in range(2):  # a second click changes nothing
        await _name(client, row["id"], card, intent="card_repayment")
        assert await _flows(client) == _money("500.00", "100.00", "400.00")
        balances = await _balances(client)
        assert (balances["DBS"], balances["Citi Card"]) == (Decimal("1380.00"), Decimal("-20.00"))
        rows = (await _get(client, f"/statements/{statement}/review"))["transactions"]
        assert not any(row["to_confirm"] for row in rows)

    # Another answer takes its place, and the first one can be given again.
    await _name(client, row["id"], shop, intent="expense", category="SHOPPING")
    assert await _flows(client) == _money("500.00", "120.00", "380.00")
    assert (await _balances(client)).get("Citi Card", Decimal("0")) == Decimal("0")
    await _name(client, row["id"], card, intent="card_repayment")

    # The bill lists the payment too: it is one payment.
    bill = _bank_csv(*MARCH, "70.00", "50.00", [("2026-03-10", "THANK YOU", "", "20.00")])
    await _upload(client, "citi.csv", bill, "Citi", account_id=card)
    assert await _flows(client) == _money("500.00", "100.00", "400.00")
    assert (await _balances(client))["Citi Card"] == Decimal("50.00")


FIRST_BILL = _bank_csv(
    *MARCH, "0.00", "-145.00", [("2026-03-06", "SHOES", "210.00", ""), ("2026-03-24", "SHOES REFUND", "", "65.00")]
)


async def test_the_files_go_to_the_accounts_that_the_person_made(client: AsyncClient, model_names_rows) -> None:
    """The files print no account number. A new card owes nothing at first, and it is a card all the same."""
    model_names_rows(
        {"SHOES": "SHOPPING", "SHOES REFUND": "REFUND", "PAY ACME": "SALARY"}
        | dict.fromkeys(["HAWKER", "XK-4471"], "DINING")
    )
    for name, kind in (("DBS Savings", "ASSET"), ("Citi Card", "LIABILITY"), ("Citizens", "LIABILITY")):
        await _account(client, name, kind)

    await _upload(client, "a.csv", FIRST_BILL, "Citi")
    await _upload(client, "b.csv", FILE, "DBS")

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("1380.00"), Decimal("145.00"))
    assert not {"DBS", "Citi"} & balances.keys()


async def test_a_file_that_may_be_of_two_accounts_asks(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"PAY ACME": "SALARY"} | dict.fromkeys(["HAWKER", "XK-4471"], "DINING"))
    accounts = [await _account(client, name, "ASSET") for name in ("DBS Savings", "DBS Joint")]

    statement = await _upload(client, "dbs.csv", FILE, "DBS")

    assert (await _get(client, f"/statements/{statement}/review"))["status"] == "parsed"
    refused = await _approve(client, statement, create_account_if_missing=True)
    assert refused.status_code == 400 and refused.json()["error_id"] == "custody_account_required", refused.text
    chosen = await _approve(client, statement, account_id=accounts[1])
    assert chosen.status_code == 200, chosen.text
    assert (await _balances(client))["DBS Joint"] == Decimal("1380.00")


async def test_the_bills_of_a_new_card_are_of_one_card(client: AsyncClient, model_names_rows) -> None:
    """Nobody made an account. The first bill opens with 0.00, the next one with the debt that it left."""
    model_names_rows({"SHOES": "SHOPPING", "SHOES REFUND": "REFUND", "BOOKS": "SHOPPING"})
    second = _bank_csv("2026-04-01", "2026-04-30", "-145.00", "-200.00", [("2026-04-03", "BOOKS", "55.00", "")])

    first = await _upload(client, "a.csv", FIRST_BILL, "Citi")
    await _upload(client, "b.csv", second, "Citi")

    assert (await _get(client, f"/statements/{first}/review"))["custody_account_type"] == "LIABILITY"
    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("Citi")}
    assert held == {"Citi": Decimal("200.00")}
