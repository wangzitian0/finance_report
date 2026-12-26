"""The database itself refuses an entry that is written around the service (#2576)."""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from src.audit import JournalEntrySourceType
from src.ledger import AccountType, Direction, JournalEntryAuthorityState, JournalEntryStatus
from src.ledger.orm.journal import JournalEntry
from tests.ledger._ledger_helpers import make_account, make_entry


async def test_direct_database_bypass_interception(db, test_user) -> None:
    uid = test_user.id
    db.add(
        JournalEntry(
            user_id=uid,
            entry_date=date(2024, 1, 15),
            memo="Bypass",
            source_type=JournalEntrySourceType.MANUAL,
            decision_authority_state=JournalEntryAuthorityState.ANCHORED,
            decision_anchor_id=None,
            status=JournalEntryStatus.DRAFT,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError)):
        await db.flush()
    await db.rollback()

    cash = await make_account(db, uid, f"Cash {uuid4()}", AccountType.ASSET)
    sales = await make_account(db, uid, f"Sales {uuid4()}", AccountType.INCOME)
    await make_entry(
        db,
        uid,
        [(cash.id, Direction.DEBIT, "100"), (sales.id, Direction.CREDIT, "50")],
        entry_date=date(2024, 1, 15),
        decision_authority_state=JournalEntryAuthorityState.LEGACY_UNPROVEN,
        decision_anchor_id=None,
    )
    with pytest.raises((DBAPIError, IntegrityError)):
        await db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    await db.rollback()
