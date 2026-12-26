from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import Result, Select, event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from src.audit.money import Currency
from src.config import settings
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.platform import BASE_CURRENCY_KEY
from src.platform.orm.app_config import AppConfig
from tests.ledger._ledger_helpers import make_account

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


async def test_create_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_accounts: list[Account]
):
    entry_data = {
        "entry_date": "2023-01-15",
        "memo": "Test entry",
        "lines": [
            {"account_id": str(seeded_accounts[0].id), "direction": "DEBIT", "amount": "100.00", "currency": "SGD"},
            {"account_id": str(seeded_accounts[1].id), "direction": "CREDIT", "amount": "100.00", "currency": "SGD"},
        ],
    }
    response = await client.post("/journal-entries", json=entry_data)
    assert response.status_code == status.HTTP_201_CREATED
    data = response.json()
    assert data["id"] is not None
    assert data["entry_date"] == "2023-01-15"
    assert data["memo"] == "Test entry"
    assert data["status"] == "draft"
    assert len(data["lines"]) == 2
    result = await db.execute(select(JournalEntry).where(JournalEntry.id == UUID(data["id"])))
    entry = result.scalar_one()
    assert entry is not None
    assert entry.user_id == test_user.id
    assert entry.entry_date == date(2023, 1, 15)
    assert entry.memo == "Test entry"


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


async def test_effective_usd_base_defaults_line_currency_at_ledger_boundary(
    client: AsyncClient, db: AsyncSession, test_user: User
) -> None:
    accounts = [
        Account(user_id=test_user.id, name="USD Cash", type=AccountType.ASSET, currency="USD"),
        Account(user_id=test_user.id, name="USD Income", type=AccountType.INCOME, currency="USD"),
    ]
    db.add_all(accounts)
    await db.flush()
    account_ids = [account.id for account in accounts]
    await db.commit()
    update = await client.put("/users/me/settings/base-currency", json={"base_currency": "USD"})
    assert update.status_code == 200, update.text
    response = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2026-01-15",
            "memo": "USD base entry",
            "lines": [
                {"account_id": str(account_ids[0]), "direction": "DEBIT", "amount": "100.00"},
                {"account_id": str(account_ids[1]), "direction": "CREDIT", "amount": "100.00"},
            ],
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    assert {line["currency"] for line in response.json()["lines"]} == {"USD"}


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


async def test_post_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_entries: list[JournalEntry]
):
    draft_entry = next((e for e in seeded_entries if e.status == JournalEntryStatus.DRAFT), None)
    assert draft_entry is not None, "No draft entry found"
    response = await client.post(f"/journal-entries/{draft_entry.id}/postings")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["status"] == "posted"
    response = await client.post(f"/journal-entries/{draft_entry.id}/postings")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "draft" in response.json()["detail"].lower()
    non_existent_id = uuid4()
    response = await client.post(f"/journal-entries/{non_existent_id}/postings")
    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_void_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user: User, seeded_entries: list[JournalEntry]
):
    posted_entry = next((e for e in seeded_entries if e.status == JournalEntryStatus.POSTED), None)
    assert posted_entry is not None, "No posted entry found"
    void_request = {"reason": "Test void reason"}
    response = await client.post(f"/journal-entries/{posted_entry.id}/voidings", json=void_request)
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["status"] == "posted"
    assert "VOID:" in data["memo"]
    await db.refresh(posted_entry)
    assert posted_entry.status == JournalEntryStatus.VOID
    assert posted_entry.void_reason == "Test void reason"
    assert posted_entry.void_reversal_entry_id is not None
    draft_entry = next((e for e in seeded_entries if e.status == JournalEntryStatus.DRAFT), None)
    assert draft_entry is not None, "seeded_entries fixture must contain a draft entry"
    response = await client.post(f"/journal-entries/{draft_entry.id}/voidings", json=void_request)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "posted" in response.json()["detail"].lower()
    non_existent_id = uuid4()
    response = await client.post(f"/journal-entries/{non_existent_id}/voidings", json=void_request)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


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


async def test_journal_router_error_responses(client: AsyncClient) -> None:
    unknown = await client.post(
        "/journal-entries",
        json={
            "entry_date": str(date.today()),
            "memo": "Unknown",
            "lines": [
                {"account_id": str(uuid4()), "direction": "DEBIT", "amount": "100.00", "currency": "SGD"},
                {"account_id": str(uuid4()), "direction": "CREDIT", "amount": "100.00", "currency": "SGD"},
            ],
        },
    )
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST and "not found" in unknown.json()["detail"].lower()

    bad_payload = await client.post("/journal-entries", json={"entry_date": "2024-01-01", "lines": "bad"})
    assert bad_payload.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


async def test_journal_wire_bounds_and_tags_validation(client: AsyncClient, db: AsyncSession, test_user: User) -> None:
    from pydantic import ValidationError as PydanticValidationError

    from src.ledger import Direction
    from src.schemas.journal import JournalLineCreate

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


async def _post_draft(
    client: AsyncClient,
    debit_id,
    credit_id,
    memo: str,
    d_amt: str,
    c_amt: str,
    d_ccy: str = "SGD",
    c_ccy: str = "SGD",
    fx_rate: str | None = None,
) -> tuple[dict, object]:
    d_line = {"account_id": str(debit_id), "direction": "DEBIT", "amount": d_amt, "currency": d_ccy}
    if fx_rate:
        d_line["fx_rate"] = fx_rate
    payload = {
        "entry_date": "2026-07-18",
        "memo": memo,
        "rationale": "Checked.",
        "lines": [d_line, {"account_id": str(credit_id), "direction": "CREDIT", "amount": c_amt, "currency": c_ccy}],
    }
    return payload, await client.post("/journal-entries", json=payload)


@pytest.mark.parametrize("change", ["user_override", "operator_default"])
async def test_ledger_79_9_post_uses_the_base_currency_stored_on_the_draft(
    client: AsyncClient, db: AsyncSession, test_user, change: str
) -> None:
    created_base = Currency(settings.base_currency).code
    changed_base = "USD" if created_base != "USD" else "EUR"
    debit = await make_account(db, test_user.id, f"payroll cash {uuid4()}", AccountType.ASSET, created_base)
    credit = await make_account(
        db, test_user.id, f"payroll income {uuid4()}", AccountType.INCOME, created_base, commit=True
    )
    _, created = await _post_draft(
        client, debit.id, credit.id, "Monthly payroll", "8000.00", "8000.00", created_base, created_base
    )
    assert created.status_code == 201
    entry_id = UUID(created.json()["id"])
    if change == "user_override":
        assert (
            await client.put("/users/me/settings/base-currency", json={"base_currency": changed_base})
        ).status_code == 200
    else:
        db.add(AppConfig(key=BASE_CURRENCY_KEY, value=changed_base))
        await db.commit()
    assert (await client.get("/users/me/settings/base-currency")).json() == {"base_currency": changed_base}
    posted = await client.post(f"/journal-entries/{entry_id}/postings")
    assert posted.status_code == 200 and {ln["currency"] for ln in posted.json()["lines"]} == {created_base}
    assert await db.scalar(select(JournalEntry.base_currency).where(JournalEntry.id == entry_id)) == created_base


def _reverse_unordered_journal_line_reads(state: ORMExecuteState) -> Result | None:
    stmt = state.statement
    if (
        state.is_select
        and isinstance(stmt, Select)
        and not stmt._order_by_clauses
        and any(col.get("expr") is JournalLine for col in stmt.column_descriptions)
    ):
        return state.invoke_statement(statement=stmt.order_by(JournalLine.line_no.desc()))
    return None


@contextmanager
def _reverse_line_reads() -> Iterator[None]:
    event.listen(Session, "do_orm_execute", _reverse_unordered_journal_line_reads)
    try:
        yield
    finally:
        event.remove(Session, "do_orm_execute", _reverse_unordered_journal_line_reads)


async def test_a_posted_entry_keeps_the_order_of_its_lines(client: AsyncClient, db: AsyncSession, test_user) -> None:
    debit = await make_account(db, test_user.id, f"checking {uuid4()}", AccountType.ASSET)
    credit = await make_account(db, test_user.id, f"equity {uuid4()}", AccountType.EQUITY, commit=True)

    _, r1 = await _post_draft(client, debit.id, credit.id, "Checking Deposit", "1000.00", "1000.00")
    draft1 = r1.json()["id"]
    with _reverse_line_reads():
        assert [
            ln.account_id
            for ln in await db.scalars(select(JournalLine).where(JournalLine.journal_entry_id == UUID(draft1)))
        ] == [credit.id, debit.id]
        posted = await client.post(f"/journal-entries/{draft1}/postings")
    assert posted.status_code == 200 and [ln["account_id"] for ln in posted.json()["lines"]] == [
        str(debit.id),
        str(credit.id),
    ]
