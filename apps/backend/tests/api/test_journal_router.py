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


@pytest.fixture
async def seeded_entries(db: AsyncSession, test_user: User, seeded_accounts: list[Account]):
    entries = []
    draft_entry = JournalEntry(
        id=uuid4(),
        user_id=test_user.id,
        entry_date=date(2023, 1, 15),
        memo="Test draft entry",
        status=JournalEntryStatus.DRAFT,
    )
    db.add(draft_entry)
    await db.flush()
    draft_line_debit = JournalLine(
        id=uuid4(),
        journal_entry_id=draft_entry.id,
        account_id=seeded_accounts[0].id,
        direction="DEBIT",
        amount=Decimal("100.00"),
        currency="SGD",
    )
    draft_line_credit = JournalLine(
        id=uuid4(),
        journal_entry_id=draft_entry.id,
        account_id=seeded_accounts[1].id,
        direction="CREDIT",
        amount=Decimal("100.00"),
        currency="SGD",
    )
    db.add(draft_line_debit)
    db.add(draft_line_credit)
    entries.append(draft_entry)
    posted_entry = JournalEntry(
        id=uuid4(),
        user_id=test_user.id,
        entry_date=date(2023, 1, 16),
        memo="Test posted entry",
        status=JournalEntryStatus.POSTED,
    )
    db.add(posted_entry)
    await db.flush()
    posted_line_debit = JournalLine(
        id=uuid4(),
        journal_entry_id=posted_entry.id,
        account_id=seeded_accounts[0].id,
        direction="DEBIT",
        amount=Decimal("200.00"),
        currency="SGD",
    )
    posted_line_credit = JournalLine(
        id=uuid4(),
        journal_entry_id=posted_entry.id,
        account_id=seeded_accounts[1].id,
        direction="CREDIT",
        amount=Decimal("200.00"),
        currency="SGD",
    )
    db.add(posted_line_debit)
    db.add(posted_line_credit)
    entries.append(posted_entry)
    await db.commit()
    for entry in entries:
        await db.refresh(entry, ["lines"])
    return entries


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


async def test_list_journal_entries(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_entries: list[JournalEntry]
):
    response = await client.get("/journal-entries")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"] >= len(seeded_entries)
    assert len(data["items"]) > 0
    response = await client.get("/journal-entries?status_filter=draft")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"] >= 1
    assert all((item["status"] == "draft" for item in data["items"]))
    start_date = date(2023, 1, 1)
    end_date = date(2023, 12, 31)
    response = await client.get(f"/journal-entries?start_date={start_date}&end_date={end_date}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"] >= 1
    response = await client.get("/journal-entries?limit=1&offset=0")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert len(data["items"]) <= 1


async def test_get_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_entries: list[JournalEntry]
):
    entry = seeded_entries[0]
    response = await client.get(f"/journal-entries/{entry.id}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["id"] == str(entry.id)
    assert data["memo"] == entry.memo
    non_existent_id = uuid4()
    response = await client.get(f"/journal-entries/{non_existent_id}")
    assert response.status_code == status.HTTP_404_NOT_FOUND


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


async def test_journal_wire_bounds_and_tags_validation(client: AsyncClient, db: AsyncSession, test_user: User) -> None:
    from pydantic import ValidationError as PydanticValidationError

    from src.ledger import Direction
    from src.schemas.journal import JournalLineCreate
    from tests.ledger._ledger_helpers import make_account

    cash = await make_account(db, test_user.id, "Wire Cash", AccountType.ASSET)
    rev = await make_account(db, test_user.id, "Wire Rev", AccountType.INCOME, commit=True)
    for bad_amount in ("10000000000000000.00", "1E+20", "10.123"):
        with pytest.raises(PydanticValidationError):
            JournalLineCreate(account_id=cash.id, direction=Direction.DEBIT, amount=bad_amount, currency="SGD")
    for bad_fx in ("1000000000000.000000", "1E+15", "1.1234567"):
        with pytest.raises(PydanticValidationError):
            JournalLineCreate(
                account_id=cash.id, direction=Direction.DEBIT, amount="100.00", currency="USD", fx_rate=bad_fx
            )
    for bad_tags in ({"rate": 1.25}, {"nested": [1, 1e16]}, {"bad\x00key": "ok"}, {"key": "bad\x00val"}):
        resp = await client.post(
            "/journal-entries",
            json={
                "entry_date": str(date.today()),
                "memo": "Bad tags",
                "lines": [
                    {
                        "account_id": str(cash.id),
                        "direction": "DEBIT",
                        "amount": "100.00",
                        "currency": "SGD",
                        "tags": bad_tags,
                    },
                    {"account_id": str(rev.id), "direction": "CREDIT", "amount": "100.00", "currency": "SGD"},
                ],
            },
        )
        assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


async def test_void_journal_entry_truncates_memo_to_500_chars(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_accounts: list[Account]
) -> None:
    memo = "M" * 500
    create_resp = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-01-01",
            "memo": memo,
            "rationale": "At-limit memo reversal truncation check",
            "lines": [
                {"account_id": str(seeded_accounts[0].id), "direction": "DEBIT", "amount": "10.00", "currency": "SGD"},
                {"account_id": str(seeded_accounts[1].id), "direction": "CREDIT", "amount": "10.00", "currency": "SGD"},
            ],
        },
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.text
    entry_id = create_resp.json()["id"]
    assert (await client.post(f"/journal-entries/{entry_id}/postings")).status_code == status.HTTP_200_OK
    void_resp = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Correction"})
    assert void_resp.status_code == status.HTTP_200_OK
    reversal_memo = void_resp.json()["memo"]
    assert len(reversal_memo) == 500 and reversal_memo == ("VOID: " + memo)[:500]
