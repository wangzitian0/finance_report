"""Entering something again after its journal entry was voided.

A decision authorizes at most one live entry. A void entry no longer holds the decision, so a person can
enter the same manual entry again.
"""

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountType, JournalEntryStatus, calculate_account_balance
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry

pytestmark = pytest.mark.asyncio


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


@pytest.mark.parametrize("status_before", ["posted", "reconciled"])
async def test_a_reversal_entry_cannot_be_voided(client: AsyncClient, db, test_user, status_before):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id, bank_id = test_user.id, bank.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    # A memo that only looks like a reversal stays an ordinary entry.
    body = {"entry_date": "2025-01-05", "memo": "VOID: cheque 12", "lines": lines}
    entry_id = (await client.post("/journal-entries", json=body)).json()["id"]
    assert (await client.post(f"/journal-entries/{entry_id}/postings")).status_code == 200
    if status_before == "reconciled":
        entry = await db.get(JournalEntry, UUID(entry_id))
        entry.status = JournalEntryStatus.RECONCILED
        await db.commit()
    assert (await client.get(f"/journal-entries/{entry_id}")).json()["is_reversal"] is False
    voided = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Wrong posting"})
    reversal_id = voided.json()["id"]
    assert voided.json()["is_reversal"] is True

    again = await client.post(f"/journal-entries/{reversal_id}/voidings", json={"reason": "Undo the void"})

    assert again.status_code == 400, again.text
    assert "reversal" in again.json()["detail"]
    listed = (await client.get("/journal-entries")).json()
    assert {item["id"]: item["is_reversal"] for item in listed["items"]} == {entry_id: False, reversal_id: True}
    assert (await client.get(f"/journal-entries/{reversal_id}")).json()["is_reversal"] is True
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("0.00")


async def test_two_identical_creations_after_a_void_both_answer_with_one_entry(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    for day in range(1, 6):
        body = {"entry_date": f"2025-01-0{day}", "memo": "Coffee", "rationale": "First note", "lines": lines}
        first = (await client.post("/journal-entries", json=body)).json()["id"]
        assert (await client.post(f"/journal-entries/{first}/postings")).status_code == 200
        await _void(client, first)
        again = {**body, "rationale": "Another note"}

        responses = await asyncio.gather(*(client.post("/journal-entries", json=again) for _ in range(2)))

        assert [r.status_code for r in responses] == [201, 201], [r.text for r in responses]
        assert responses[0].json()["id"] == responses[1].json()["id"]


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
