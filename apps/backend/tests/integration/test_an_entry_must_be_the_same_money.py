"""A statement row is money moving on one account, one way, by one amount.

An entry is that money only when it moves the same account, the same way. Every expected result below is worked out
by hand from the entry and the row that the test sends in.
"""

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.extraction.base.source_vocabulary import TransactionDirection
from src.extraction.orm.layer2 import AtomicTransaction
from src.identity.extension.sql import User
from src.reconciliation.extension.matching import (
    acquire_matching_run_lock,
    execute_matching,
    match_rows_with_hand_entries,
)
from src.reconciliation.orm.reconciliation import ReconciliationStatus
from tests.integration.test_user_case_journeys import _account, _approve, _balances, _bank_csv, _get, _upload

pytestmark = pytest.mark.integration

MEMO = "LANDLORD PTE LTD"


async def _books(client: AsyncClient) -> dict[str, str]:
    return {
        name: await _account(client, label, kind)
        for name, label, kind in [
            ("dbs", "DBS Savings", "ASSET"),
            ("ocbc", "OCBC Savings", "ASSET"),
            ("card", "Citi Card", "LIABILITY"),
            ("rent", "Office Rent", "EXPENSE"),
            ("sales", "Sales", "INCOME"),
        ]
    }


async def _manual_entry(
    client: AsyncClient, books: dict[str, str], lines: list[tuple[str, str, str]], memo: str = MEMO
) -> str:
    draft = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-05-08",
            "memo": memo,
            "lines": [
                {"account_id": books[account], "direction": side, "amount": amount, "currency": "SGD"}
                for side, account, amount in lines
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text
    return draft.json()["id"]


async def _upload_one_row(client: AsyncClient, account: str | None, out: str, into: str) -> str:
    closing = str(Decimal("5000.00") - Decimal(out or "0") + Decimal(into or "0"))
    export = _bank_csv("2026-05-01", "2026-05-31", "5000.00", closing, [("2026-05-08", MEMO, out, into)])
    form = {"account_id": account} if account else {}
    return await _upload(client, "may.csv", export, "DBS", **form)


async def _run_matching_for_one_row(client: AsyncClient, account: str | None, out: str, into: str) -> str:
    statement = await _upload_one_row(client, account, out, into)
    run = await client.post("/reconciliation/runs", json={"statement_id": statement})
    assert run.status_code == 200, run.text
    return statement


async def _categorise(client: AsyncClient, statement: str) -> None:
    for row in (await _get(client, f"/statements/{statement}/review"))["transactions"]:
        corrected = await client.post(
            "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "DINING"}
        )
        assert corrected.status_code == 201, corrected.text


async def _entry_statuses(client: AsyncClient) -> list[str]:
    return sorted(entry["status"] for entry in (await _get(client, "/journal-entries"))["items"])


PAID_FROM_DBS = [("DEBIT", "rent", "1000.00"), ("CREDIT", "dbs", "1000.00")]
PAID_FROM_OCBC = [("DEBIT", "rent", "1000.00"), ("CREDIT", "ocbc", "1000.00")]
CARD_REPAID = [("DEBIT", "card", "1000.00"), ("CREDIT", "dbs", "1000.00")]
CARD_PURCHASE = [("DEBIT", "rent", "1000.00"), ("CREDIT", "card", "1000.00")]


@pytest.mark.parametrize(
    "entry,statement_account,out,into,is_the_same_money",
    [
        pytest.param(PAID_FROM_DBS, "dbs", "1000.00", "", True, id="paid from the account"),
        pytest.param(PAID_FROM_DBS, "dbs", "", "1000.00", False, id="row comes in, entry paid out"),
        pytest.param(PAID_FROM_OCBC, "dbs", "1000.00", "", False, id="entry paid from another account"),
        pytest.param(CARD_REPAID, "card", "", "1000.00", True, id="card statement shows the repayment"),
        pytest.param(CARD_REPAID, "card", "1000.00", "", False, id="card purchase is not the repayment"),
        pytest.param(CARD_PURCHASE, "card", "1000.00", "", True, id="card statement shows the purchase"),
        pytest.param(CARD_PURCHASE, "card", "", "1000.00", False, id="card refund is not the purchase"),
        pytest.param(PAID_FROM_DBS, None, "1000.00", "", True, id="unlinked statement, same way"),
        pytest.param(PAID_FROM_DBS, None, "", "1000.00", False, id="unlinked statement, opposite way"),
    ],
)
async def test_an_entry_is_taken_for_a_row_only_on_the_same_account_the_same_way(
    client: AsyncClient,
    entry: list[tuple[str, str, str]],
    statement_account: str | None,
    out: str,
    into: str,
    is_the_same_money: bool,
) -> None:
    books = await _books(client)
    await _manual_entry(client, books, entry)

    statement = await _run_matching_for_one_row(
        client, books[statement_account] if statement_account else None, out, into
    )

    assert (await _get(client, "/reconciliation/pending"))["items"] == []
    unmatched = (await _get(client, f"/reconciliation/unmatched?statement_id={statement}"))["items"]
    assert await _entry_statuses(client) == (["reconciled"] if is_the_same_money else ["posted"])
    assert len(unmatched) == (0 if is_the_same_money else 1)


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 100.00; unclassified cash 100.00, discrepancy 0.00)",
    reason="The cash-flow statement cannot yet split one expense paid partly in cash and partly on a card",
)
async def test_only_the_part_on_the_account_counts(client: AsyncClient) -> None:
    """1000.00 of rent, 900.00 from the bank and 100.00 on the card, is not a bank payment of 1000.00."""
    books = await _books(client)
    await _manual_entry(
        client, books, [("DEBIT", "rent", "1000.00"), ("CREDIT", "dbs", "900.00"), ("CREDIT", "card", "100.00")]
    )

    await _run_matching_for_one_row(client, books["dbs"], "1000.00", "")

    assert await _entry_statuses(client) == ["posted"]
    [suggestion] = (await _get(client, "/reconciliation/pending"))["items"]
    assert Decimal(suggestion["score_breakdown"]["amount_gap"]) == Decimal("100.00")
    accepted = await client.patch(f"/reconciliation/matches/{suggestion['id']}", json={"action": "accept"})
    assert accepted.status_code == 400, accepted.text


async def test_money_out_and_money_in_do_not_add_up_to_a_payment(client: AsyncClient) -> None:
    books = await _books(client)
    await _manual_entry(client, books, [("DEBIT", "rent", "600.00"), ("CREDIT", "dbs", "600.00")])
    await _manual_entry(client, books, [("DEBIT", "dbs", "400.00"), ("CREDIT", "sales", "400.00")])

    await _run_matching_for_one_row(client, books["dbs"], "1000.00", "")

    assert await _entry_statuses(client) == ["posted", "posted"]


@pytest.mark.parametrize("matching_ran", [True, False], ids=["after a matching run", "approval alone"])
@pytest.mark.parametrize(
    "decision,dbs_after",
    [
        # The user takes the hand-recorded entry out: the bank then holds what the statement closes on.
        pytest.param("void the entry", "4000.00", id="void the hand-recorded entry"),
        # The user says they are two payments: both are booked, 5000.00 - 900.00 - 1000.00.
        pytest.param("reject the suggestion", "3100.00", id="reject the suggestion"),
    ],
)
async def test_approval_waits_while_a_hand_recorded_entry_may_be_the_row(
    client: AsyncClient, decision: str, dbs_after: str, matching_ran: bool
) -> None:
    books = await _books(client)
    entry_id = await _manual_entry(client, books, [("DEBIT", "rent", "900.00"), ("CREDIT", "dbs", "900.00")])
    upload = _run_matching_for_one_row if matching_ran else _upload_one_row
    statement = await upload(client, books["dbs"], "1000.00", "")
    await _categorise(client, statement)

    held = await _approve(client, statement)

    assert held.status_code == 409, held.text
    assert "match_pending" in held.json()["detail"]
    # The review page reads this field to say what the user must decide.
    review = await _get(client, f"/statements/{statement}/review")
    assert review["validation_error"] == "Economic review required: match_pending"
    assert (await _balances(client))["DBS Savings"] == Decimal("-900.00")

    if decision == "void the entry":
        voided = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "typed the wrong amount"})
        assert voided.status_code == 200, voided.text
    else:
        [suggestion] = (await _get(client, "/reconciliation/pending"))["items"]
        rejected = await client.patch(f"/reconciliation/matches/{suggestion['id']}", json={"action": "reject"})
        assert rejected.status_code == 200, rejected.text

    approved = await _approve(client, statement)
    assert approved.status_code == 200, approved.text
    assert (await _balances(client))["DBS Savings"] == Decimal(dbs_after)


async def test_a_held_suggestion_can_be_accepted_after_the_approval_linked_an_account(client: AsyncClient) -> None:
    """The statement names no account when it is matched; the held approval then creates one."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_DBS, memo="May rent")
    statement = await _run_matching_for_one_row(client, None, "1000.00", "")

    held = await _approve(client, statement, create_account_if_missing=True, auto_fill_default_categories=True)

    assert held.status_code == 409, held.text
    assert "match_pending" in held.json()["detail"]
    [suggestion] = (await _get(client, "/reconciliation/pending"))["items"]
    accepted = await client.patch(f"/reconciliation/matches/{suggestion['id']}", json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text
    approved = await _approve(client, statement, create_account_if_missing=True, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    assert await _entry_statuses(client) == ["posted", "reconciled"]  # the opening balance and the rent, once


@pytest.mark.parametrize("categories", ["chosen by the user", "filled by default"])
async def test_approval_alone_does_not_book_a_hand_recorded_payment_again(client: AsyncClient, categories: str) -> None:
    """Nobody ran matching. The two ways an approval posts rows must both look at the books first."""
    books = await _books(client)
    # The memo reads like the bank's own line, so the match is certain enough to need no decision.
    await _manual_entry(client, books, PAID_FROM_DBS)
    statement = await _upload_one_row(client, books["dbs"], "1000.00", "")

    if categories == "chosen by the user":
        await _categorise(client, statement)
        approved = await _approve(client, statement)
    else:
        approved = await _approve(client, statement, auto_fill_default_categories=True)

    assert approved.status_code == 200, approved.text
    # 5000.00 opening less the 1000.00 rent, once.
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Office Rent"]) == (Decimal("4000.00"), Decimal("1000.00"))
    assert await _entry_statuses(client) == ["posted", "reconciled"]


async def test_approval_alone_still_books_a_row_paid_from_another_account(client: AsyncClient) -> None:
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_OCBC, memo="May rent")
    statement = await _upload_one_row(client, books["dbs"], "1000.00", "")

    approved = await _approve(client, statement, auto_fill_default_categories=True)

    assert approved.status_code == 200, approved.text
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("4000.00"), Decimal("-1000.00"))


async def test_a_payment_from_another_account_does_not_cover_a_row_of_an_account_the_approval_makes(
    client: AsyncClient,
) -> None:
    """The entry reads like the bank's line, but it left OCBC. The new account gets the row."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_OCBC)
    statement = await _upload_one_row(client, None, "1000.00", "")

    approved = await _approve(client, statement, create_account_if_missing=True, auto_fill_default_categories=True)

    assert approved.status_code == 200, approved.text
    accounts = await _get(client, "/accounts?include_balance=true")
    [new_account] = [a for a in accounts["items"] if a["id"] == approved.json()["account_id"]]
    assert Decimal(new_account["balance"]) == Decimal("4000.00")  # what the statement closes on
    assert (await _balances(client))["OCBC Savings"] == Decimal("-1000.00")


async def test_a_row_without_a_known_posting_account_is_not_compared(
    client: AsyncClient, db: AsyncSession, test_user: User
) -> None:
    """Nothing says which account the row will be posted to, so no entry can be taken for it."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_DBS)
    row = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 5, 8),
        description=MEMO,
        amount=Decimal("1000.00"),
        direction=TransactionDirection.OUT,
        currency="SGD",
        dedup_hash=uuid4().hex + uuid4().hex,
        source_documents=[],
    )
    db.add(row)
    await db.commit()

    assert await match_rows_with_hand_entries(db, user_id=test_user.id, transactions=[row], currency="SGD") == []


async def test_a_category_correction_posts_the_row_again_whatever_was_typed_in_since(client: AsyncClient) -> None:
    """The row is booked already. A payment typed in later is another payment, and a correction is not the place
    to merge the two."""
    books = await _books(client)
    statement = await _upload_one_row(client, books["dbs"], "1000.00", "")
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    await _manual_entry(client, books, PAID_FROM_DBS)
    [row] = (await _get(client, f"/statements/{statement}/review"))["transactions"]

    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "DINING"}
    )

    assert corrected.status_code == 201, corrected.text
    # 5000.00 opening less the statement's row and the payment typed in later.
    assert (await _balances(client))["DBS Savings"] == Decimal("3000.00")


async def test_nothing_of_a_statement_is_posted_while_one_row_waits_for_a_decision(client: AsyncClient) -> None:
    """One hand entry, two rows that could be it. The row posted beside a waiting suggestion would be the second
    booking if the person then says that the suggestion names the wrong row."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_DBS, memo="May rent")
    rows = [("2026-05-07", "ACME HARDWARE", "1000.00", ""), ("2026-05-08", "BETA STATIONERY", "1000.00", "")]
    export = _bank_csv("2026-05-01", "2026-05-31", "5000.00", "3000.00", rows)
    statement = await _upload(client, "may.csv", export, "DBS", account_id=books["dbs"])

    held = await _approve(client, statement, auto_fill_default_categories=True)

    assert held.status_code == 409, held.text
    assert await _entry_statuses(client) == ["posted"]  # the hand entry alone
    [first] = (await _get(client, "/reconciliation/pending"))["items"]
    rejected = await client.patch(f"/reconciliation/matches/{first['id']}", json={"action": "reject"})
    assert rejected.status_code == 200, rejected.text
    # The entry is free again, so the other row is now asked about.
    held = await _approve(client, statement, auto_fill_default_categories=True)
    assert held.status_code == 409, held.text
    [second] = (await _get(client, "/reconciliation/pending"))["items"]
    accepted = await client.patch(f"/reconciliation/matches/{second['id']}", json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text
    approved = await _approve(client, statement, auto_fill_default_categories=True)
    assert approved.status_code == 200, approved.text
    # 5000.00 opening less two payments of 1000.00: one is the hand entry, one is posted.
    assert (await _balances(client))["DBS Savings"] == Decimal("3000.00")


_WAITING_FOR_AN_ADVISORY_LOCK = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


async def test_an_approval_waits_for_a_matching_run_that_started_first(
    client: AsyncClient, db_engine: AsyncEngine, test_user: User
) -> None:
    """A run takes its lock and then the rows. An approval that held a row while it waited would deadlock with it,
    and one that had read the rows before it waited would not know what the run decided."""
    books = await _books(client)
    await _manual_entry(client, books, PAID_FROM_DBS)
    statement = await _upload_one_row(client, books["dbs"], "1000.00", "")
    user_id = UUID(str(test_user.id))

    async with async_sessionmaker(db_engine, class_=AsyncSession)() as run:
        await acquire_matching_run_lock(run, user_id=user_id)  # the run is under way
        approval = asyncio.create_task(_approve(client, statement, auto_fill_default_categories=True))
        async with asyncio.timeout(20):
            while not (await run.execute(_WAITING_FOR_AN_ADVISORY_LOCK)).scalar_one():
                assert not approval.done(), approval.result().text
                await asyncio.sleep(0.05)
        [match] = await execute_matching(run, user_id=user_id, currency="SGD")  # the run claims the row
        assert match.status == ReconciliationStatus.AUTO_ACCEPTED
        await run.commit()

    response = await approval
    assert response.status_code == 200, response.text
    assert (await _balances(client))["DBS Savings"] == Decimal("4000.00")  # the payment, once
