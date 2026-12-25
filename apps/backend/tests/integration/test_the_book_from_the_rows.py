"""Files of several accounts in, reports out, with the entries worked out from the rows of all files together."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from src.book.extension import payers
from src.config import settings
from src.pricing.orm.market_data import FxRate
from tests.integration.test_core_journeys_books import _flows
from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _money, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

SAYS = {
    "PAY ACME": "SALARY",
    "GROCER": "GROCERIES",
    "CITI CARD PAYMENT": "CARD_REPAYMENT",
    "PAYMENT THANK YOU": "CARD_REPAYMENT",
    "SHOES": "SHOPPING",
    "FX TO USD": "TRANSFER",
    "FX FROM SGD": "TRANSFER",
}
# Name, account, and the file. The last day of January is on both bank files, and the bill is paid from the bank.
FILES = {
    "january": (
        "DBS Savings",
        _bank_csv(
            "2026-01-01",
            "2026-01-31",
            "1000.00",
            "1350.00",
            [
                ("2026-01-05", "PAY ACME", "", "500.00"),
                ("2026-01-20", "CITI CARD PAYMENT", "120.00", ""),
                ("2026-01-31", "GROCER", "30.00", ""),
            ],
        ),
    ),
    "february": (
        "DBS Savings",
        _bank_csv(
            "2026-01-31",
            "2026-02-28",
            "1380.00",
            "1310.00",
            [("2026-01-31", "GROCER", "30.00", ""), ("2026-02-10", "XK 4471", "40.00", "")],
        ),
    ),
    "card": (
        "Citi Card",
        _bank_csv(
            "2026-01-01",
            "2026-01-31",
            "120.00",
            "60.00",
            [("2026-01-21", "PAYMENT THANK YOU", "", "120.00"), ("2026-01-25", "SHOES", "60.00", "")],
        ),
    ),
}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The model knows the payers of ``SAYS``. Gives the texts that it was asked for."""
    texts: list[str] = []

    async def answer(_site, _role, prompt: str, **_options) -> str:
        rows = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"index"')]
        texts.extend(row["text"] for row in rows)
        return json.dumps([{"index": row["index"], "category": SAYS.get(row["text"], "TO_CONFIRM")} for row in rows])

    monkeypatch.setattr(settings, "book_from_rows", True)
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(payers, "complete_text", answer)
    return texts


@pytest.mark.parametrize(
    "order", [("january", "february", "card"), ("card", "february", "january")], ids=["in-order", "backwards"]
)
async def test_the_reports_are_the_same_in_any_order_of_upload(client: AsyncClient, asked: list[str], order) -> None:
    accounts = {
        name: await _account(client, name, kind)
        for name, kind in (("DBS Savings", "ASSET"), ("Citi Card", "LIABILITY"))
    }
    statements = {}
    for name in order:
        account, content = FILES[name]
        statements[name] = await _upload(client, f"{name}.csv", content, account[:4], account_id=accounts[account])

    for statement in statements.values():
        assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"
    # Earned: 500. Spent: 30 once, 60 on the card and 40 that nobody knows. The payment of the bill is neither.
    assert await _flows(client) == _money("500.00", "130.00", "370.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("1310.00"), Decimal("60.00"))
    assert balances["Expense - To Confirm"] == Decimal("40.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-02-28")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("1310.00"),
        Decimal("60.00"),
    )
    assert sheet["is_balanced"]

    # A file that is taken away takes only its own rows along: the day that both bank files list stays.
    gone = await client.delete(f"/statements/{statements['february']}")
    assert gone.status_code == 204, gone.text
    assert await _flows(client) == _money("500.00", "90.00", "410.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("1350.00")


async def test_money_changed_into_another_currency_is_not_income(client: AsyncClient, db, asked: list[str]) -> None:
    """The dollars arrive two days after the money left, on a day on which nothing left in dollars."""
    db.add(
        FxRate(base_currency="USD", quote_currency="SGD", rate_date=date(2026, 1, 1), rate=Decimal("1.25"), source="t")
    )
    await db.commit()
    month = ("2026-01-01", "2026-01-31")
    left = _bank_csv(*month, "1000.00", "750.00", [("2026-01-10", "FX TO USD", "250.00", "")])
    came = _bank_csv(*month, "0.00", "200.00", [("2026-01-12", "FX FROM SGD", "", "200.00")])

    await _upload(client, "sgd.csv", left, "DBS")
    await _upload(client, "usd.csv", came.replace(b"SGD,2026", b"USD,2026"), "HSBC")

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-01-31")
    assert Decimal(sheet["total_assets"]) == Decimal("1000.00")
