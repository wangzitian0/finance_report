"""Two amounts in one currency are one and the same movement only when they are equal.

A bank row that differs from a journal entry is not accepted as that entry without a person, and two transfer legs
that differ are not paired, so the difference is never booked as a gain or loss on exchange. Every amount below is
worked out by hand from the rows and entries the test sends in.
"""

from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from src.reconciliation.extension import matching
from src.reconciliation.orm.reconciliation import ReconciliationTransferPair

from tests.integration.test_user_case_journeys import _account, _approve, _balances, _bank_csv, _get, _upload

pytestmark = [pytest.mark.integration, pytest.mark.old_path]


async def _manual_entry(client: AsyncClient, memo: str, debit: str, credit: str, amount: str) -> None:
    draft = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-05-08",
            "memo": memo,
            "lines": [
                {"account_id": debit, "direction": "DEBIT", "amount": amount, "currency": "SGD"},
                {"account_id": credit, "direction": "CREDIT", "amount": amount, "currency": "SGD"},
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text


async def _match_a_payment_of_1000(client: AsyncClient, entry_amounts: list[str], memo: str) -> list[str]:
    """Book the entries by hand, upload a bank export with one payment of 1000.00, and run matching."""
    bank = await _account(client, "DBS Savings", "ASSET")
    rent = await _account(client, "Office Rent", "EXPENSE")
    for amount in entry_amounts:
        await _manual_entry(client, memo, rent, bank, amount)
    export = _bank_csv(
        "2026-05-01", "2026-05-31", "5000.00", "4000.00", [("2026-05-08", "LANDLORD PTE LTD", "1000.00", "")]
    )
    statement = await _upload(client, "may.csv", export, "DBS", account_id=bank)
    run = await client.post("/reconciliation/runs", json={"statement_id": statement})
    assert run.status_code == 200, run.text
    entries = (await _get(client, "/journal-entries"))["items"]
    return sorted(entry["status"] for entry in entries)


@pytest.mark.parametrize(
    "entry_amounts,accepted,gap",
    [
        (["1000.00"], True, None),
        (["900.00"], False, "100.00"),
        (["999.99"], False, "0.01"),
        (["600.00", "400.00"], True, None),
        (["600.00", "399.00"], False, "1.00"),
    ],
)
async def test_a_bank_row_is_accepted_by_itself_only_for_the_same_amount(
    client: AsyncClient, entry_amounts: list[str], accepted: bool, gap: str | None
) -> None:
    statuses = await _match_a_payment_of_1000(client, entry_amounts, "LANDLORD PTE LTD")

    pending = (await _get(client, "/reconciliation/pending"))["items"]
    if accepted:
        assert statuses == ["reconciled"] * len(entry_amounts)
        assert pending == []
    else:
        assert statuses == ["posted"] * len(entry_amounts)
        [suggestion] = pending
        assert suggestion["match_score"] < 85
        assert Decimal(suggestion["score_breakdown"]["amount_gap"]) == Decimal(gap)


async def test_the_model_score_does_not_accept_a_different_amount(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []

    async def certain(prompt: str) -> int:
        prompts.append(prompt)
        return 100

    monkeypatch.setattr(matching, "ai_semantic_score", certain)

    statuses = await _match_a_payment_of_1000(client, ["900.00"], "Office rent for May")

    assert prompts
    assert statuses == ["posted"]
    [suggestion] = (await _get(client, "/reconciliation/pending"))["items"]
    assert Decimal(str(suggestion["score_breakdown"]["ai_semantic"])) == 100
    assert suggestion["match_score"] == 84


async def _transfer(client: AsyncClient, arrived: str) -> None:
    """1000.00 leaves one SGD account and ``arrived`` reaches another; both rows are marked as a transfer."""
    current = await _account(client, "DBS Current", "ASSET")
    savings = await _account(client, "DBS Savings", "ASSET")
    for bank, filename, opening, closing, out, into in [
        (current, "current.csv", "5000.00", "4000.00", "1000.00", ""),
        (savings, "savings.csv", "0.00", arrived, "", arrived),
    ]:
        export = _bank_csv("2026-05-01", "2026-05-31", opening, closing, [("2026-05-08", "FAST TRANSFER", out, into)])
        statement = await _upload(client, filename, export, "DBS", account_id=bank)
        review = await _get(client, f"/statements/{statement}/review")
        for row in review["transactions"]:
            corrected = await client.post(
                "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "TRANSFER"}
            )
            assert corrected.status_code == 201, corrected.text
        approved = await _approve(client, statement)
        assert approved.status_code == 200, approved.text


@pytest.mark.parametrize(
    "arrived,paired,still_in_transit",
    [
        ("1000.00", True, "0.00"),
        pytest.param(
            "950.00",
            False,
            "50.00",
            marks=pytest.mark.known_invariant_gap(
                "processing_not_cleared: 50.00 SGD is still in transit",
                reason="1000.00 left and 950.00 arrived: nothing says what the 50.00 was, so it stays in transit",
            ),
        ),
    ],
)
async def test_transfer_legs_pair_only_for_the_same_amount(
    client: AsyncClient, db: AsyncSession, arrived: str, paired: bool, still_in_transit: str
) -> None:
    await _transfer(client, arrived)

    memos = sorted(entry["memo"] for entry in (await _get(client, "/journal-entries"))["items"])
    assert not [memo for memo in memos if memo.startswith("Realized FX")]
    assert await db.scalar(select(func.count()).select_from(ReconciliationTransferPair)) == int(paired)
    report = await _get(client, "/reports/income-statement?start_date=2026-05-01&end_date=2026-05-31")
    assert (Decimal(report["total_income"]), Decimal(report["total_expenses"])) == (Decimal("0"), Decimal("0"))
    balances = await _balances(client)
    assert (balances["DBS Current"], balances["DBS Savings"]) == (Decimal("4000.00"), Decimal(arrived))
    pending = await _get(client, "/reconciliation/transfers/pending")
    assert len(pending["items"]) == (0 if paired else 2)
    summary = await _get(client, "/reconciliation/transfers/summary")
    assert Decimal(summary["current_balance"]) == Decimal(still_in_transit)
