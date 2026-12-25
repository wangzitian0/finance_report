"""#3508 slice 1: a person confirms the nature of an account through the API."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountNature, AccountType, get_or_create_processing_account
from src.ledger.orm.account import Account


async def test_create_confirms_the_nature_and_returns_it(client: AsyncClient):
    created = await client.post("/accounts", json={"name": "Flat", "type": "ASSET", "nature": "investment_property"})
    assert created.status_code == 201, created.text
    assert (created.json()["nature"], created.json()["suggested_nature"]) == ("investment_property", None)

    silent = await client.post("/accounts", json={"name": "Unsorted", "type": "ASSET"})
    assert (silent.status_code, silent.json()["nature"]) == (201, None)

    listed = {item["name"]: item["nature"] for item in (await client.get("/accounts")).json()["items"]}
    assert listed == {"Flat": "investment_property", "Unsorted": None}


async def test_create_rejects_a_nature_of_another_account_type(client: AsyncClient):
    resp = await client.post("/accounts", json={"name": "Visa", "type": "ASSET", "nature": "credit_card"})

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Nature credit_card belongs to a LIABILITY account; this account is ASSET"
    assert (await client.get("/accounts")).json()["total"] == 0

    unknown = await client.post("/accounts", json={"name": "Visa", "type": "ASSET", "nature": "piggy_bank"})
    assert unknown.status_code == 422, unknown.text


async def test_update_confirms_clears_and_validates_the_nature(client: AsyncClient, db: AsyncSession, test_user):
    account = Account(
        user_id=test_user.id,
        name="Savings",
        type=AccountType.ASSET,
        currency="SGD",
        suggested_nature=AccountNature.CASH,
    )
    db.add(account)
    await db.commit()
    url = f"/accounts/{account.id}"

    confirmed = await client.put(url, json={"nature": "cash"})
    assert confirmed.status_code == 200, confirmed.text
    assert (confirmed.json()["nature"], confirmed.json()["suggested_nature"]) == ("cash", "cash")

    wrong = await client.put(url, json={"nature": "loan"})
    assert wrong.status_code == 400, wrong.text
    assert wrong.json()["detail"] == "Nature loan belongs to a LIABILITY account; this account is ASSET"

    renamed = await client.put(url, json={"name": "Rainy day"})
    assert renamed.json()["nature"] == "cash", "an update that names no nature keeps it"

    cleared = await client.put(url, json={"nature": None})
    assert (cleared.json()["nature"], cleared.json()["suggested_nature"]) == (None, "cash")


@pytest.mark.parametrize("nature", ["cash", None])
async def test_the_nature_of_a_system_account_cannot_be_changed(
    client: AsyncClient, db: AsyncSession, test_user, nature
):
    processing = await get_or_create_processing_account(db, test_user.id, currency="SGD")
    await db.commit()

    resp = await client.put(f"/accounts/{processing.id}", json={"nature": nature})

    assert resp.status_code == 400, resp.text
    assert "System accounts cannot be modified or deleted" in resp.json()["detail"]
    await db.refresh(processing)
    assert processing.nature is AccountNature.CASH_IN_TRANSIT


@pytest.mark.parametrize(
    ("nature", "account_type"),
    [
        ("cash_in_transit", "ASSET"),
        ("opening_balance", "EQUITY"),
        ("unexplained_gap", "EQUITY"),
        ("valuation_reserve", "EQUITY"),
    ],
)
async def test_a_person_cannot_set_a_nature_that_only_the_system_sets(client: AsyncClient, nature, account_type):
    detail = f"Nature {nature} is set by the system only"
    created = await client.post("/accounts", json={"name": "Mine", "type": account_type, "nature": nature})
    assert (created.status_code, created.json().get("detail")) == (400, detail), created.text

    mine = (await client.post("/accounts", json={"name": "Mine", "type": account_type})).json()
    updated = await client.put(f"/accounts/{mine['id']}", json={"nature": nature})
    assert (updated.status_code, updated.json().get("detail")) == (400, detail), updated.text

    stored = (await client.get("/accounts")).json()["items"]
    assert [(item["name"], item["nature"]) for item in stored] == [("Mine", None)]
