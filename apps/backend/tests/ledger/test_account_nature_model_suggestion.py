"""#3508: the model suggests the nature of an account, a person confirms it, and reports read only the confirmed one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
from uuid import UUID

from httpx import AsyncClient
import pytest
from sqlalchemy import Update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.identity.extension.sql import User
from src.ledger import AccountNature, AccountType, suggest_natures_with_model
from src.ledger.base.nature import NATURE_DEFINITIONS, SYSTEM_ONLY_NATURES
from src.ledger.orm.account import Account
from src.llm import ModelCallFailed, ModelFailureKind

_URL = "/accounts/nature-suggestions"
_HEADING = "Accounts, one JSON object per line"


async def _create(client: AsyncClient, name: str, account_type: str, **extra: str) -> str:
    response = await client.post("/accounts", json={"name": name, "type": account_type, "currency": "SGD", **extra})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _natures(client: AsyncClient) -> dict[str, tuple[str | None, str | None]]:
    response = await client.get("/accounts", params={"limit": 500})
    assert response.status_code == 200, response.text
    return {item["name"]: (item["nature"], item["suggested_nature"]) for item in response.json()["items"]}


def _asked(prompt: str) -> list[dict]:
    return [json.loads(line) for line in prompt.split(_HEADING, 1)[1].splitlines() if line.startswith("{")]


def _reply_by_name(answers: dict[str, str | None]) -> Callable[[str], str]:
    def reply(prompt: str) -> str:
        return json.dumps([{"index": row["index"], "nature": answers.get(row["name"])} for row in _asked(str(prompt))])

    return reply


# ``ignore_hosts`` keeps the app under test out of the recording: only the model is replayed.
@pytest.mark.uc("UC-03")
@pytest.mark.vcr(ignore_hosts=["test"])
async def test_the_real_model_suggests_and_only_a_confirmation_classifies(client: AsyncClient, vcr_llm) -> None:
    """The recorded reply of the real model to the request that production sends. A changed prompt fails here."""
    expected = {
        "Bank of China Shares": "listed_security",  # the name rule of the code reads "bank" and suggests cash
        "Car Financing": "loan",
        "Card Late Interest": "interest_expense",
        "Condo Unit Rented To Tenants": "investment_property",
        "DBS Altitude Visa": "credit_card",
        "Great Eastern Endowment Policy": "retirement_and_insurance",
        "Stock Dividends": "dividend_income",
    }
    types = {
        "Bank of China Shares": "ASSET",
        "Car Financing": "LIABILITY",
        "Card Late Interest": "EXPENSE",
        "Condo Unit Rented To Tenants": "ASSET",
        "DBS Altitude Visa": "LIABILITY",
        "Great Eastern Endowment Policy": "ASSET",
        "Stock Dividends": "INCOME",
    }
    ids = {name: await _create(client, name, account_type) for name, account_type in types.items()}
    assert (await _natures(client))["Bank of China Shares"] == (None, "cash")

    response = await client.post(_URL)

    assert response.status_code == 200, response.text
    assert response.json() == {"asked": len(expected), "suggested": len(expected)}
    assert await _natures(client) == {name: (None, nature) for name, nature in expected.items()}

    confirmed = await client.put(f"/accounts/{ids['Car Financing']}", json={"nature": "loan"})
    assert confirmed.status_code == 200, confirmed.text
    assert (await _natures(client))["Car Financing"] == ("loan", "loan")


async def test_only_an_unclassified_account_of_the_user_is_asked_and_only_a_fitting_answer_is_kept(
    client: AsyncClient, db: AsyncSession, test_user: User, fake_llm
) -> None:
    await _create(client, "Confirmed Savings", "ASSET", nature="cash")
    await _create(client, "Founder Capital", "EQUITY")
    await _create(client, "Wrong Type", "ASSET")
    await _create(client, "System Only", "ASSET")
    await _create(client, "No Idea Bank", "ASSET")
    await _create(client, "Invented", "LIABILITY")
    bound = await _create(client, "Plan 1234567", "LIABILITY")
    db.add(
        BankCustodyBinding(
            user_id=test_user.id, institution="ACME Card", account_last4="4321", currency="SGD", account_id=UUID(bound)
        )
    )
    other = User(email="other-nature@example.com", hashed_password="hashed")
    db.add(other)
    await db.flush()
    db.add(Account(user_id=other.id, name="Someone Else", type=AccountType.ASSET, currency="SGD"))
    db.add(Account(user_id=test_user.id, name="Processing", type=AccountType.ASSET, currency="SGD", is_system=True))
    await db.commit()
    sent = fake_llm(
        _reply_by_name(
            {
                "Wrong Type": "credit_card",
                "System Only": "cash_in_transit",
                "Invented": "car_loan",
                "Plan <NUM>": "loan",
                "Confirmed Savings": "fund",
            }
        )
    )

    response = await client.post(_URL)

    assert response.status_code == 200, response.text
    assert response.json() == {"asked": 5, "suggested": 1}
    [prompt] = sent
    assert {row["name"]: (row["type"], row.get("institution")) for row in _asked(prompt)} == {
        "Invented": ("LIABILITY", None),
        "No Idea Bank": ("ASSET", None),
        "Plan <NUM>": ("LIABILITY", "ACME Card"),
        "System Only": ("ASSET", None),
        "Wrong Type": ("ASSET", None),
    }
    natures = await _natures(client)
    assert natures["Plan 1234567"] == (None, "loan")
    assert natures["No Idea Bank"] == (None, "cash"), "an abstaining model keeps the suggestion of the code"
    assert natures["Wrong Type"] == natures["System Only"] == natures["Invented"] == (None, None)
    assert natures["Confirmed Savings"] == ("cash", None)


async def test_a_confirmation_that_arrives_during_the_call_is_left_alone(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = await _create(client, "Holding", "ASSET")

    async def confirm_then_answer(*_args: object, **_kwargs: object) -> str:
        assert (await client.put(f"/accounts/{account_id}", json={"nature": "fund"})).status_code == 200
        return '[{"index": 0, "nature": "property"}]'

    monkeypatch.setattr("src.llm.extension.agent.complete_text", confirm_then_answer)

    response = await client.post(_URL)

    assert response.json() == {"asked": 1, "suggested": 0}
    assert (await _natures(client))["Holding"] == ("fund", None)


async def test_overlapping_requests_with_replies_in_opposite_orders_both_store(
    client: AsyncClient, db_engine: AsyncEngine, test_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests write the same rows. Both write them in one order, so neither waits for the other in a circle."""
    for name in ("First", "Second"):
        await _create(client, name, "ASSET")
    calls, both_asked = [], asyncio.Event()

    async def answer_in_opposite_orders(_site: object, _tier: object, prompt: str, **_kwargs: object) -> str:
        calls.append(prompt)
        indexes = [row["index"] for row in _asked(prompt)]
        if len(calls) == 2:
            indexes.reverse()
            both_asked.set()
        await asyncio.wait_for(both_asked.wait(), timeout=5)
        return json.dumps([{"index": index, "nature": "fund"} for index in indexes])

    monkeypatch.setattr("src.llm.extension.agent.complete_text", answer_in_opposite_orders)
    wrote, both_wrote = [], asyncio.Event()

    class _HoldsItsFirstRow(AsyncSession):
        """After its first write, wait for the other request to write too, so both hold a row at the same time."""

        async def execute(self, statement, *args, **kwargs):
            result = await super().execute(statement, *args, **kwargs)
            if isinstance(statement, Update) and self not in wrote:
                wrote.append(self)
                if len(wrote) == 2:
                    both_wrote.set()
                # The other request cannot write while it waits for this row, so go on after a while.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(both_wrote.wait(), timeout=2)
            return result

    maker = async_sessionmaker(db_engine, class_=_HoldsItsFirstRow, expire_on_commit=False)

    outcomes = await asyncio.gather(
        suggest_natures_with_model(maker, test_user.id, institutions={}),
        suggest_natures_with_model(maker, test_user.id, institutions={}),
    )

    assert [(outcome.asked, outcome.suggested) for outcome in outcomes] == [(2, 2), (2, 2)]
    assert await _natures(client) == {"First": (None, "fund"), "Second": (None, "fund")}


@pytest.mark.parametrize(
    ("reply", "status"),
    [("I cannot help with that.", 502), (ModelCallFailed(ModelFailureKind.TIMEOUT, "slow"), 504)],
    ids=["no-array", "timeout"],
)
async def test_a_failed_call_is_an_error_and_stores_nothing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, reply: str | Exception, status: int
) -> None:
    await _create(client, "Holding", "ASSET")

    async def answer(*_args: object, **_kwargs: object) -> str:
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("src.llm.extension.agent.complete_text", answer)

    response = await client.post(_URL)

    assert response.status_code == status, response.text
    assert (await _natures(client))["Holding"] == (None, None)


async def test_a_user_who_turned_ai_off_sends_nothing(client: AsyncClient, fake_llm) -> None:
    await _create(client, "Holding", "ASSET")
    assert (await client.patch("/users/me/settings", json={"enable_ai_classification": False})).status_code == 200
    sent = fake_llm("[]")

    response = await client.post(_URL)

    assert response.status_code == 409, response.text
    assert sent == []


async def test_nothing_to_classify_makes_no_call(client: AsyncClient, fake_llm) -> None:
    await _create(client, "Confirmed Savings", "ASSET", nature="cash")
    sent = fake_llm("[]")

    response = await client.post(_URL)

    assert response.json() == {"asked": 0, "suggested": 0}
    assert sent == []


@pytest.mark.no_db
def test_every_nature_that_the_model_may_suggest_has_one_definition() -> None:
    askable = {
        nature
        for nature in AccountNature
        if nature not in SYSTEM_ONLY_NATURES and nature is not AccountNature.OWNER_EQUITY  # the only equity choice
    }
    assert set(NATURE_DEFINITIONS) == askable
    assert all(text.strip() for text in NATURE_DEFINITIONS.values())
