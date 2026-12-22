from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType, SourceTypeDowngradeError, promote_entry_source_type
from src.extraction import BankStatementStatus, TransactionDirection
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation import execute_matching
from src.reconciliation.orm.reconciliation import ReconciliationMatchJournalEntry
from tests.factories import (
    AccountFactory,
    AtomicTransactionFactory,
    StatementSummaryFactory,
    UploadedDocumentFactory,
    UserFactory,
)

pytestmark = pytest.mark.asyncio


async def _add_accounts(db: AsyncSession, uid):
    return (
        await AccountFactory.create_async(db, user_id=uid, name=f"B {uuid4()}"),
        await AccountFactory.create_async(db, user_id=uid, name=f"I {uuid4()}", type=AccountType.INCOME),
        await AccountFactory.create_async(db, user_id=uid, name=f"E {uuid4()}", type=AccountType.EXPENSE),
    )


@pytest.mark.parametrize(
    "source_type",
    [
        JournalEntrySourceType.MANUAL.value,
        JournalEntrySourceType.USER_CONFIRMED.value,
        JournalEntrySourceType.AUTO_MATCHED.value,
        JournalEntrySourceType.AUTO_PARSED.value,
    ],
)
async def test_public_journal_api_rejects_caller_selected_source_type(
    client: AsyncClient, db: AsyncSession, test_user, source_type: str
) -> None:
    bank, income, _ = await _add_accounts(db, test_user.id)
    await db.commit()
    resp = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2024-01-16",
            "memo": f"Entry {source_type}",
            "source_type": source_type,
            "lines": [
                {"account_id": str(bank.id), "direction": "DEBIT", "amount": "50.00", "currency": "SGD"},
                {"account_id": str(income.id), "direction": "CREDIT", "amount": "50.00", "currency": "SGD"},
            ],
        },
    )
    assert resp.status_code == 422
