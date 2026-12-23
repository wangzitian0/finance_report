"""Entering something again after its journal entry was voided.

A decision authorizes at most one live entry. A void entry no longer holds the decision, so the same
manual entry, the same category, and a derived opening balance can all be posted again.
"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.ledger import AccountType, JournalEntryStatus, calculate_account_balance, list_opening_positions
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account

pytestmark = pytest.mark.asyncio

APPROVE = {"create_account_if_missing": False, "auto_fill_default_categories": False}


async def _void(client: AsyncClient, entry_id) -> None:
    response = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Wrong posting"})
    assert response.status_code == 200, response.text


async def _live_entries(db: AsyncSession, *where) -> list[tuple]:
    await db.rollback()
    rows = await db.execute(
        select(JournalEntry.id, JournalEntry.decision_anchor_id).where(
            JournalEntry.status != JournalEntryStatus.VOID, ~JournalEntry.memo.startswith("VOID:"), *where
        )
    )
    return [tuple(row) for row in rows]


@pytest.mark.parametrize("second_note", ["First note", "Another note"], ids=["same-note", "new-note"])
async def test_a_voided_manual_entry_can_be_entered_again(client: AsyncClient, db, test_user, second_note):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id, bank_id = test_user.id, bank.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]

    async def _enter(note: str) -> str:
        body = {"entry_date": "2025-01-05", "memo": "Coffee", "rationale": note, "lines": lines}
        created = await client.post("/journal-entries", json=body)
        assert created.status_code == 201, created.text
        posted = await client.post(f"/journal-entries/{created.json()['id']}/postings")
        assert posted.status_code == 200, posted.text
        return created.json()["id"]

    first = await _enter("First note")
    await _void(client, first)
    await db.rollback()

    second = await _enter(second_note)

    assert second != first
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-5.00")
    # Again: the second void gets its own reversal, and two void entries do not block a third entry.
    await _void(client, second)
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("0.00")
    third = await _enter(second_note)
    assert third not in {first, second}
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-5.00")


async def test_a_deleted_draft_can_be_entered_again_with_another_note(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    body = {"entry_date": "2025-01-05", "memo": "Coffee", "rationale": "First note", "lines": lines}
    first = await client.post("/journal-entries", json=body)
    assert first.status_code == 201, first.text
    assert (await client.delete(f"/journal-entries/{first.json()['id']}")).status_code == 204

    second = await client.post("/journal-entries", json={**body, "rationale": "Another note"})

    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]


async def test_two_live_entries_still_cannot_share_a_decision(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id = test_user.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    body = {"entry_date": "2025-01-05", "memo": "Coffee", "lines": lines}
    assert (await client.post("/journal-entries", json=body)).status_code == 201
    [(_, decision_id)] = await _live_entries(db, JournalEntry.memo == "Coffee")
    twin = JournalEntry(
        id=uuid4(),
        user_id=user_id,
        entry_date=date(2025, 1, 5),
        memo="Twin",
        decision_anchor_id=decision_id,
        decision_authority_state="anchored",
    )
    db.add(twin)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def _statement(db, user_id, account_id, file_hash, month, opening, closing, description, amount):
    statement = build_statement(user_id, file_hash, 88)
    statement.account_id = account_id
    statement.period_start, statement.period_end = date(2025, month, 1), date(2025, month, 28)
    statement.opening_balance, statement.closing_balance = Decimal(opening), Decimal(closing)
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, month, 5),
        description=description,
        amount=Decimal(amount),
        direction="OUT",
    )
    ids = statement.id, txn.id
    await db.commit()
    return ids


async def _correct(client: AsyncClient, txn_id, category: str) -> None:
    response = await client.post(
        "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": category}
    )
    assert response.status_code == 201, response.text


async def _approve(client: AsyncClient, statement_id) -> None:
    response = await client.post(f"/statements/{statement_id}/approvals", json=APPROVE)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "first_category,in_between",
    [("TRANSFER", "void"), ("TRANSFER", "DINING"), ("DINING", "void")],
    ids=["transfer-void-transfer", "transfer-dining-transfer", "dining-void-dining"],
)
async def test_a_row_can_be_decided_the_same_way_again(
    client: AsyncClient, db, test_user, monkeypatch, first_category, in_between
):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Re-decide Bank")
    bank_id = bank.id
    statement_id, txn_id = await _statement(
        db, user_id, bank_id, "hash_redecide", 1, "100.00", "70.00", "Unlabeled movement", "30.00"
    )
    await _correct(client, txn_id, first_category)
    await _approve(client, statement_id)
    of_the_row = JournalEntry.source_id == txn_id
    [(entry_id, _)] = await _live_entries(db, of_the_row)
    if in_between == "void":
        await _void(client, entry_id)
    else:
        await _correct(client, txn_id, in_between)
    await db.rollback()

    await _correct(client, txn_id, first_category)

    [(again_id, _)] = await _live_entries(db, of_the_row)
    assert again_id != entry_id
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


async def test_a_run_posted_leg_can_be_voided_and_then_approved(client: AsyncClient, db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Run Leg Bank")
    bank_id = bank.id
    statement_id, txn_id = await _statement(
        db, user_id, bank_id, "hash_run_leg", 1, "100.00", "70.00", "Transfer to savings", "30.00"
    )
    run = await client.post("/reconciliation/runs", json={})
    assert run.json()["matches_created"] == 1, run.text
    [(leg_id, _)] = await _live_entries(db, JournalEntry.source_id == txn_id)
    await _void(client, leg_id)

    await _correct(client, txn_id, "TRANSFER")
    await _approve(client, statement_id)

    assert len(await _live_entries(db, JournalEntry.source_id == txn_id)) == 1
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


@pytest.mark.parametrize("set_again_by_hand", [False, True], ids=["posted-by-approval", "set-again-by-user"])
async def test_a_voided_opening_balance_does_not_block_the_next_statement(
    client: AsyncClient, db, test_user, monkeypatch, set_again_by_hand
):
    """The next statement needs the account's opening balance: approval posts it again, or the user set it."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Opening Bank")
    bank_id = bank.id
    january, january_txn = await _statement(
        db, user_id, bank_id, "hash_opening_jan", 1, "100.00", "70.00", "Lunch", "30.00"
    )
    await _correct(client, january_txn, "DINING")
    await _approve(client, january)
    opening = JournalEntry.memo.startswith("Opening balance")
    [(opening_id, _)] = await _live_entries(db, opening)
    await _void(client, opening_id)
    if set_again_by_hand:
        response = await client.post(
            "/accounts/opening-balances", json={"entry_date": "2025-01-01", "balances": {str(bank_id): "100.00"}}
        )
        assert response.status_code == 201, response.text
    february, february_txn = await _statement(
        db, user_id, bank_id, "hash_opening_feb", 2, "70.00", "65.00", "Cafe", "5.00"
    )
    await _correct(client, february_txn, "DINING")

    await _approve(client, february)

    [(again_id, _)] = await _live_entries(db, JournalEntry.memo.startswith("Opening balance"))
    assert again_id != opening_id
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("65.00")
    positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
    assert [(p.journal_entry_id, p.amount, p.state) for p in positions if p.account_id == bank_id] == [
        (again_id, Decimal("100.00"), "authoritative")
    ]
