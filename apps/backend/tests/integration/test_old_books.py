"""Books that the old path made are worked out again from the rows, and what a person said stays."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import settings
from src.old_books import convert_old_books
from tests.integration.test_core_journeys_books import _flows
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_the_book_from_the_rows import FILES, SAYS
from tests.integration.test_user_case_journeys import _account, _approve, _balances, _get, _money, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]


async def test_old_books_are_worked_out_again(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, model_names_rows, db_engine
) -> None:
    model_names_rows(SAYS)
    monkeypatch.setattr(settings, "book_from_rows", False)
    bank = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    loan = await _account(client, "Home Loan", "LIABILITY")
    # One entry that a person typed, for the bank and for a loan without statements.
    typed = await client.post(
        "/accounts/opening-balances", json={"entry_date": "2025-12-31", "balances": {bank: "1000.00", loan: "9000.00"}}
    )
    assert typed.status_code == 201, typed.text
    statements = {}
    for name, account, of in (("january", bank, "DBS"), ("card", card, "Citi"), ("february", bank, "DBS")):
        statements[name] = await _upload(client, f"{name}.csv", FILES[name][1], of, account_id=account)
        if (await _get(client, f"/statements/{statements[name]}/review"))["status"] != "approved":
            approved = await _approve(client, statements[name], auto_fill_default_categories=True)
            assert approved.status_code == 200, approved.text
    rows = (await _get(client, f"/statements/{statements['february']}/review"))["transactions"]
    unknown = next(row for row in rows if row["description"] == "XK 4471")
    said = await client.post(
        "/statements/corrections", json={"transaction_id": unknown["id"], "corrected_category": "UTILITIES"}
    )
    assert said.status_code == 201, said.text
    old = await _balances(client)
    assert [old[name] for name in ("DBS Savings", "Citi Card", "Home Loan")] == [
        Decimal("1310.00"),
        Decimal("60.00"),
        Decimal("9000.00"),
    ]

    monkeypatch.setattr(settings, "book_from_rows", True)
    for _ in range(2):
        await convert_old_books(async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False))

        # Salary 500.00, and spending of 30.00 for food, 60.00 for shoes and the 40.00 that a person named.
        assert await _flows(client) == _money("500.00", "130.00", "370.00")
        new = await _balances(client)
        assert [new[name] for name in ("DBS Savings", "Citi Card", "Home Loan")] == [
            Decimal("1310.00"),
            Decimal("60.00"),
            Decimal("9000.00"),
        ]
        assert new["Expense - Utilities"] == Decimal("40.00")
        [named] = [of for of in (await _get(client, "/book/payers"))["items"] if of["by_person"]]
        assert (named["payer"], named["category"]) == ("out XK", "UTILITIES")
