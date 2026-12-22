from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4
import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def seeded_accounts(db: AsyncSession, test_user: User):
    accounts = []
    cash_account = Account(id=uuid4(), user_id=test_user.id, name="Cash", type=AccountType.ASSET, currency="SGD")
    db.add(cash_account)
    accounts.append(cash_account)
    income_account = Account(
        id=uuid4(), user_id=test_user.id, name="Service Income", type=AccountType.INCOME, currency="SGD"
    )
    db.add(income_account)
    accounts.append(income_account)
    await db.commit()
    for acc in accounts:
        await db.refresh(acc)
    return accounts


async def test_create_unbalanced_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_accounts: list[Account]
):
    invalid_data = {
        "entry_date": "2023-01-15",
        "memo": "Invalid entry",
        "lines": [
            {"account_id": str(seeded_accounts[0].id), "direction": "DEBIT", "amount": "100.00"},
            {"account_id": str(seeded_accounts[1].id), "direction": "CREDIT", "amount": "99.00"},
        ],
    }
    response = await client.post("/journal-entries", json=invalid_data)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "not balanced" in response.json()["detail"].lower()


async def test_delete_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_accounts: list[Account]
):
    draft_entry = JournalEntry(
        id=uuid4(),
        user_id=test_user.id,
        entry_date=date(2023, 1, 20),
        memo="Entry to delete",
        status=JournalEntryStatus.DRAFT,
    )
    db.add(draft_entry)
    await db.flush()
    line_debit = JournalLine(
        id=uuid4(),
        journal_entry_id=draft_entry.id,
        account_id=seeded_accounts[0].id,
        direction="DEBIT",
        amount=Decimal("50.00"),
        currency="SGD",
    )
    line_credit = JournalLine(
        id=uuid4(),
        journal_entry_id=draft_entry.id,
        account_id=seeded_accounts[1].id,
        direction="CREDIT",
        amount=Decimal("50.00"),
        currency="SGD",
    )
    db.add(line_debit)
    db.add(line_credit)
    await db.commit()
    draft_id = draft_entry.id
    response = await client.delete(f"/journal-entries/{draft_id}")
    assert response.status_code == status.HTTP_204_NO_CONTENT
    result = await db.execute(select(JournalEntry).where(JournalEntry.id == draft_id))
    entry = result.scalar_one_or_none()
    assert entry is None
    response = await client.delete(f"/journal-entries/{draft_id}")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    non_existent_id = uuid4()
    response = await client.delete(f"/journal-entries/{non_existent_id}")
    assert response.status_code == status.HTTP_404_NOT_FOUND
