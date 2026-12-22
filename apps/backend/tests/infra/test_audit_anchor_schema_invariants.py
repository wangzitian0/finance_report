from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.extraction import (
    BankStatementStatus,
    DocumentStatus,
    DocumentType,
    load_evidence_lineage,
)
from src.reconciliation import ClassificationStatus, RuleType
from src.extraction.orm.layer2 import AtomicPosition, AtomicPositionSourceDocument, AtomicTransactionSourceDocument
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.journal import JournalLine
from src.reconciliation import ReconciliationStatus, sync_reconciliation_matches_journal_entry_links_batch
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationMatchJournalEntry
from tests.factories import (
    AccountFactory,
    AtomicTransactionFactory,
    JournalEntryFactory,
    UploadedDocumentFactory,
    UserFactory,
)


async def _reject_integrity(db: AsyncSession, *objects: object) -> None:
    db.add_all(objects)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def test_reconciliation_links_reject_missing_and_cross_user_entries(db: AsyncSession, test_user: User) -> None:
    other = await UserFactory.create_async(db)
    atomic = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, source_documents=[])
    entry = await JournalEntryFactory.create_async(db, user_id=test_user.id, status=JournalEntryStatus.DRAFT)
    other_entry = await JournalEntryFactory.create_async(db, user_id=other.id, status=JournalEntryStatus.DRAFT)
    missing_id = uuid4()
    match = ReconciliationMatch(
        atomic_txn_id=atomic.id,
        journal_entry_ids=[str(entry.id), str(other_entry.id), str(missing_id), "not-a-uuid"],
        match_score=100,
        score_breakdown={"anchor": 100.0},
        status=ReconciliationStatus.ACCEPTED,
    )
    db.add(match)
    await db.flush()
    mid, eid, oeid = match.id, entry.id, other_entry.id
    await sync_reconciliation_matches_journal_entry_links_batch(db, [match])
    await db.commit()
    assert await db.get(ReconciliationMatchJournalEntry, (mid, eid)) is not None
    assert (
        await db.get(ReconciliationMatchJournalEntry, (mid, oeid)) is None
        and await db.get(ReconciliationMatchJournalEntry, (mid, missing_id)) is None
    )
    for bad in (uuid4(), oeid):
        await _reject_integrity(db, ReconciliationMatchJournalEntry(match_id=mid, journal_entry_id=bad))


async def test_atomic_source_links_reject_missing_and_cross_user_documents(db: AsyncSession, test_user: User) -> None:
    other = await UserFactory.create_async(db)
    txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, source_documents=[])
    pos = AtomicPosition(
        user_id=test_user.id,
        snapshot_date=date(2026, 3, 1),
        asset_identifier=f"A-{uuid4().hex[:8]}",
        broker="Anchor",
        quantity=Decimal("1"),
        market_value=Decimal("100.00"),
        currency="SGD",
        dedup_hash=uuid4().hex + uuid4().hex,
        source_documents=[],
    )
    db.add(pos)
    await db.flush()
    t_doc = await UploadedDocumentFactory.create_async(db, user_id=test_user.id, status=DocumentStatus.COMPLETED)
    p_doc = await UploadedDocumentFactory.create_async(
        db, user_id=test_user.id, document_type=DocumentType.BROKERAGE_STATEMENT, status=DocumentStatus.COMPLETED
    )
    o_doc = await UploadedDocumentFactory.create_async(db, user_id=other.id, status=DocumentStatus.COMPLETED)
    tid, pid, odid = txn.id, pos.id, o_doc.id
    db.add_all(
        [
            AtomicTransactionSourceDocument(
                atomic_txn_id=tid, uploaded_document_id=t_doc.id, doc_type=DocumentType.BANK_STATEMENT.value, ordinal=0
            ),
            AtomicPositionSourceDocument(
                atomic_position_id=pid,
                uploaded_document_id=p_doc.id,
                doc_type=DocumentType.BROKERAGE_STATEMENT.value,
                ordinal=0,
            ),
        ]
    )
    await db.commit()
    await _reject_integrity(
        db,
        AtomicTransactionSourceDocument(
            atomic_txn_id=tid, uploaded_document_id=uuid4(), doc_type=DocumentType.BANK_STATEMENT.value, ordinal=1
        ),
    )
    await _reject_integrity(
        db,
        AtomicPositionSourceDocument(
            atomic_position_id=pid, uploaded_document_id=odid, doc_type=DocumentType.BANK_STATEMENT.value, ordinal=1
        ),
    )
