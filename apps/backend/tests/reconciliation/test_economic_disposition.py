from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import TransactionDirection
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation.extension.matching import execute_matching
from src.reconciliation.orm.reconciliation import DispositionKind
from tests.factories import AccountFactory, AtomicTransactionFactory


async def test_reconciliation_economic_disposition_1_normal_precedes_transfer(db: AsyncSession, test_user) -> None:
    uid = test_user.id
    txn = await AtomicTransactionFactory.create_async(
        db,
        user_id=uid,
        txn_date=date(2026, 7, 20),
        amount=Decimal("100.00"),
        direction=TransactionDirection.OUT,
        description="internal transfer rent",
        currency="SGD",
    )
    cash, expense = (
        await AccountFactory.create_async(db, user_id=uid, name="Cash"),
        await AccountFactory.create_async(db, user_id=uid, name="Rent", type=AccountType.EXPENSE),
    )
    entry = JournalEntry(
        user_id=uid,
        entry_date=txn.txn_date,
        memo=txn.description,
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
        lines=[
            JournalLine(account=expense, direction=Direction.DEBIT, amount=txn.amount, currency="SGD"),
            JournalLine(account=cash, direction=Direction.CREDIT, amount=txn.amount, currency="SGD"),
        ],
    )
    db.add(entry)
    await db.flush()
    matches = await execute_matching(db, user_id=uid, currency="SGD")
    assert len(matches) == 1 and (matches[0].disposition_kind, matches[0].journal_entry_ids) == (
        DispositionKind.JOURNAL_MATCH,
        [str(entry.id)],
    )
    assert (
        await db.scalar(
            select(func.count())
            .select_from(JournalLine)
            .join(Account, Account.id == JournalLine.account_id)
            .where(Account.user_id == uid, Account.code == "1199")
        )
        == 0
    )
