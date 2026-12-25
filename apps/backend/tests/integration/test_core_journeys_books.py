"""The journeys a user relies on most, through the public API, with the books worked out by hand.

A journey marked ``xfail(strict=True)`` is one where the product books wrongly today. Its reason says what a user sees.
The change that fixes it removes the mark.
Every journey also gets the books check of ``conftest.py``.
"""

import json
from collections.abc import Collection
from decimal import Decimal

import pytest
from httpx import AsyncClient

from src.book.extension import payers
from src.config import settings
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
    _totals,
    _upload,
)

pytestmark = pytest.mark.integration


class WrongBooks(Exception):
    """The journey ran to its end, and a number is not the one worked out by hand.

    The one failure an ``xfail`` journey accepts: a broken upload or approval on the way still fails the run.
    """


def _must_show(shown: object, by_hand: object) -> None:
    if shown != by_hand:
        raise WrongBooks(f"shows {shown}, worked out by hand {by_hand}")


@pytest.fixture
def model_names_rows(monkeypatch: pytest.MonkeyPatch):
    """The model places every row, and is sure of it unless the call says else. Call with ``{description: category}``."""
    monkeypatch.setattr(settings, "enable_ai_classification", True)

    def answer(categories: dict[str, str | None], *, confidence: int = 95, unsure_of: Collection[str] = ()) -> None:
        async def proposals(rows, _policy):
            return [
                CategoryProposal(category=category, confidence=30 if row.description in unsure_of else confidence)
                if (category := categories[row.description])
                else None
                for row in rows
            ]

        async def of_payers(_site, _role, prompt: str, **_options) -> str:
            asked = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"index"')]
            sure = {
                text: category for text, category in categories.items() if confidence > 30 and text not in unsure_of
            }
            return json.dumps(
                [{"index": row["index"], "category": sure.get(row["text"]) or "TO_CONFIRM"} for row in asked]
            )

        monkeypatch.setattr(transaction_classification, "propose_categories", proposals)
        monkeypatch.setattr(payers, "complete_text", of_payers)

    return answer


@pytest.fixture
def model_places_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model answer for any row: it is off, it fails, or it cannot tell."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)


async def _approve_if_waiting(client: AsyncClient, statement: str) -> None:
    """A statement that did not post by itself is approved the way the Approve button does."""
    if (await _get(client, f"/statements/{statement}/review"))["status"] == "approved":
        return
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text


async def _post(client: AsyncClient, filename: str, content: bytes, institution: str, account: str) -> None:
    statement = await _upload(client, filename, content, institution, account_id=account)
    await _approve_if_waiting(client, statement)


async def _say(client: AsyncClient, statement: str, text: str, category: str) -> None:
    """The person says on the page of the statement what one of its rows was."""
    rows = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    about = next(f"event {row['event_id']}" for row in rows if row["text"] == text)
    said = await client.put("/book/judgements", json={"about": about, "category": category})
    assert said.status_code == 204, said.text


async def _flows(client: AsyncClient) -> tuple[Decimal, Decimal, Decimal]:
    return _totals(await _income(client, "2026-01-01", "2026-12-31"))


@pytest.mark.uc("UC-11")
async def test_a_first_upload_shows_a_report_without_a_click(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"GROCER": "GROCERIES", "RENT": "HOUSING"})
    export = _bank_csv(
        "2026-01-01",
        "2026-01-31",
        "100.00",
        "60.00",
        [("2026-01-10", "GROCER", "10.00", ""), ("2026-01-31", "RENT", "30.00", "")],
    )

    statement = await _upload(client, "jan.csv", export, "DBS")
    assert len((await _get(client, f"/statements/{statement}/review"))["transactions"]) == 2

    sheet = await _get(client, "/reports/balance-sheet")
    _must_show(Decimal(sheet["total_assets"]), Decimal("60.00"))


@pytest.mark.uc("UC-15")
async def test_two_statements_that_share_a_day_book_the_shared_row_once(
    client: AsyncClient, model_places_nothing
) -> None:
    bank = await _account(client, "DBS Savings", "ASSET")
    january = _bank_csv(
        "2026-01-01",
        "2026-01-31",
        "100.00",
        "60.00",
        [("2026-01-10", "GROCER", "10.00", ""), ("2026-01-31", "RENT", "30.00", "")],
    )
    february = _bank_csv(
        "2026-01-31",
        "2026-02-28",
        "90.00",
        "55.00",
        [("2026-01-31", "RENT", "30.00", ""), ("2026-02-05", "KOPI", "5.00", "")],
    )

    await _post(client, "jan.csv", january, "DBS", bank)
    await _post(client, "feb.csv", february, "DBS", bank)

    _must_show((await _balances(client))["DBS Savings"], Decimal("55.00"))


async def _move_between_own_accounts(client: AsyncClient) -> None:
    """500.00 leaves DBS and arrives at OCBC on the same day."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    ocbc = await _account(client, "OCBC Savings", "ASSET")
    sent = _bank_csv(
        "2026-03-01", "2026-03-31", "1000.00", "500.00", [("2026-03-05", "TRANSFER TO OCBC", "500.00", "")]
    )
    received = _bank_csv(
        "2026-03-01", "2026-03-31", "200.00", "700.00", [("2026-03-05", "TRANSFER FROM DBS", "", "500.00")]
    )
    await _post(client, "dbs.csv", sent, "DBS", dbs)
    await _post(client, "ocbc.csv", received, "OCBC", ocbc)

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("500.00"), Decimal("700.00"))


@pytest.mark.uc("UC-27")
async def test_an_own_transfer_the_model_recognises_is_neither_income_nor_spending(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows({"TRANSFER TO OCBC": "TRANSFER", "TRANSFER FROM DBS": "TRANSFER"})

    await _move_between_own_accounts(client)

    _must_show(await _flows(client), _money("0.00", "0.00", "0.00"))


@pytest.mark.uc("UC-27")
async def test_an_own_transfer_the_model_cannot_place_is_neither_income_nor_spending(
    client: AsyncClient, model_places_nothing
) -> None:
    await _move_between_own_accounts(client)

    _must_show(await _flows(client), _money("0.00", "0.00", "0.00"))


async def _repay_a_card(client: AsyncClient) -> None:
    """200.00 leaves the bank and clears the card."""
    dbs = await _account(client, "DBS Savings", "ASSET")
    card = await _account(client, "Citi Card", "LIABILITY")
    bank = _bank_csv(
        "2026-04-01", "2026-04-30", "1000.00", "800.00", [("2026-04-05", "CITI CARD PAYMENT", "200.00", "")]
    )
    bill = _bank_csv("2026-04-01", "2026-04-30", "200.00", "0.00", [("2026-04-05", "PAYMENT RECEIVED", "", "200.00")])
    await _post(client, "bank.csv", bank, "DBS", dbs)
    await _post(client, "card.csv", bill, "Citi", card)

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("800.00"), Decimal("0.00"))


@pytest.mark.uc("UC-29")
async def test_a_card_repayment_the_model_recognises_is_neither_income_nor_spending(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows({"CITI CARD PAYMENT": "CARD_REPAYMENT", "PAYMENT RECEIVED": "CARD_REPAYMENT"})

    await _repay_a_card(client)

    _must_show(await _flows(client), _money("0.00", "0.00", "0.00"))


@pytest.mark.uc("UC-29")
async def test_a_card_repayment_the_model_cannot_place_is_neither_income_nor_spending(
    client: AsyncClient, model_places_nothing
) -> None:
    await _repay_a_card(client)

    _must_show(await _flows(client), _money("0.00", "0.00", "0.00"))


async def _upload_delete_and_upload_again(client: AsyncClient) -> None:
    """The same row arrives again in another export after its statement was deleted."""
    bank = await _account(client, "DBS Savings", "ASSET")
    rows = [("2026-05-08", "RENT", "1000.00", "")]
    first = await _upload(
        client, "a.csv", _bank_csv("2026-05-01", "2026-05-31", "5000.00", "4000.00", rows), "DBS", account_id=bank
    )
    await _approve_if_waiting(client, first)
    deleted = await client.delete(f"/statements/{first}")
    assert deleted.status_code == 204, deleted.text

    await _post(client, "b.csv", _bank_csv("2026-05-01", "2026-05-30", "5000.00", "4000.00", rows), "DBS", bank)

    assert (await _balances(client))["DBS Savings"] == Decimal("4000.00")


@pytest.mark.uc("UC-09")
async def test_a_deleted_statement_can_come_back_when_the_model_places_its_row(
    client: AsyncClient, model_names_rows
) -> None:
    model_names_rows({"RENT": "HOUSING"})

    await _upload_delete_and_upload_again(client)


@pytest.mark.uc("UC-09")
async def test_a_deleted_statement_can_come_back_when_the_model_places_nothing(
    client: AsyncClient, model_places_nothing
) -> None:
    await _upload_delete_and_upload_again(client)
