"""A person uploads files and presses nothing: the reports are there, and they say what nobody is sure of."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import _flows, model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import (
    _account,
    _say_account,
    _balances,
    _bank_csv,
    _get,
    _money,
    _post_entry,
    _say,
    _upload,
)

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
    shown = await _get(client, f"/statements/{statement}")
    assert shown["status"] == "approved"
    open_items = {item["code"]: item for item in (await _get(client, PACKAGE))["readiness"]["blockers"]}
    # The file says what its account holds, and the account of the best guesses is the product's own.
    assert "account_nature_unclassified" not in open_items
    rows = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    return sorted(row["text"] for row in rows if row["to_confirm"]), open_items.get("transactions_to_confirm")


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
    assert (open_item["count"], open_item["action_href"]) == (1, "/audit")
    assert "XK-4471 (20.00 SGD)" in open_item["reason"]


async def test_the_mark_goes_when_a_person_decides(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"PAY ACME": "SALARY", "HAWKER": "DINING", "XK-4471": "SHOPPING"}, unsure_of={"XK-4471"})
    statement = await _upload(client, "dbs.csv", FILE, "DBS")

    await _say(client, statement, "XK-4471", "SHOPPING")

    assert await _to_confirm(client, statement) == ([], None)
    assert await _flows(client) == _money("500.00", "120.00", "380.00")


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

    assert (await _get(client, f"/statements/{statement}"))["status"] == "parsed"
    assert "Say which account" in (await _get(client, f"/statements/{statement}"))["validation_error"]
    chosen = await _say_account(client, statement, accounts[1])
    assert chosen.status_code == 200, chosen.text
    assert (await _balances(client))["DBS Joint"] == Decimal("1380.00")


async def test_the_bills_of_a_new_card_are_of_one_card(client: AsyncClient, model_names_rows) -> None:
    """Nobody made an account. The first bill opens with 0.00, the next one with the debt that it left."""
    model_names_rows({"SHOES": "SHOPPING", "SHOES REFUND": "REFUND", "BOOKS": "SHOPPING"})
    second = _bank_csv("2026-04-01", "2026-04-30", "-145.00", "-200.00", [("2026-04-03", "BOOKS", "55.00", "")])

    first = await _upload(client, "a.csv", FIRST_BILL, "Citi")
    await _upload(client, "b.csv", second, "Citi")

    card = (await _get(client, f"/statements/{first}"))["account_id"]
    accounts = (await _get(client, "/accounts"))["items"]
    assert [account["type"] for account in accounts if account["id"] == card] == ["LIABILITY"]
    held = {name: amount for name, amount in (await _balances(client)).items() if name.startswith("Citi")}
    assert held == {"Citi": Decimal("200.00")}


async def test_a_file_says_what_its_account_is(client: AsyncClient, model_names_rows) -> None:
    """A person is asked what an account holds only when no file, name or model says it."""
    model_names_rows(
        {"SHOES": "SHOPPING", "SHOES REFUND": "REFUND", "PAY ACME": "SALARY"}
        | dict.fromkeys(["HAWKER", "XK-4471"], "DINING")
    )
    await _upload(client, "card.csv", FIRST_BILL, "Citi")
    await _upload(client, "dbs.csv", FILE, "DBS")

    async def asked_about() -> str:
        blockers = (await _get(client, PACKAGE))["readiness"]["blockers"]
        return next((item["reason"] for item in blockers if item["code"] == "account_nature_unclassified"), "")

    own = {item["name"]: item for item in (await _get(client, "/accounts"))["items"]}
    assert [(own[name]["nature"], own[name]["suggested_nature"]) for name in ("DBS", "Citi")] == [
        (None, "cash"),
        (None, "credit_card"),
    ]
    assert await asked_about() == ""

    condo = await _account(client, "Condo", "ASSET")
    await _post_entry(client, "2026-03-10", condo, await _account(client, "My own money", "EQUITY"), "900.00")

    assert (await asked_about()).endswith(" right lines: Condo.")
