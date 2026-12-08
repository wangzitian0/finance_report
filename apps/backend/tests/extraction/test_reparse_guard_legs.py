from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib

import pytest
from sqlalchemy import select

from src.audit import JournalEntrySourceType, SqlTraceRecordRepository, TraceEmitter
from src.extraction import (
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
    extraction_trace_policy_registry,
)
from src.extraction.extension.deduplication import _check_reparse_identity_conflicts
from src.extraction.extension.extraction_trace import build_extraction_trace_records
from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result
from src.extraction.extension.transaction_identity import TransactionIdentityReviewRequired
from src.ledger import JournalEntryStatus
from src.ledger.orm.journal import JournalEntry
from src.reconciliation import NamedTransfer, post_named_transfer_legs
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account
from tests.factories import JournalEntryFactory

pytestmark = pytest.mark.asyncio


def _result(digest: str, *, description: str) -> StatementExtractionResult:
    return StatementExtractionResult.create(
        producer_version="extractor@reparse-guard-test",
        source_content_digest=digest,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        statement_currency="SGD",
        institution="Bank",
        account_last4="0001",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 1, 31),
        balances=(),
        transactions=(),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            provider="fixture-provider",
            model="fixture-model",
        ),
    )


async def _stmt_with_txn(db, user_id, file_hash: str, *, description: str, amount: Decimal):
    bank = await create_statement_account(db, user_id, f"Bank {file_hash}")
    stmt = build_statement(user_id, file_hash, 90)
    stmt.account_id = bank.id
    db.add(stmt)
    await db.flush()
    old_result = _result(hashlib.sha256(file_hash.encode()).hexdigest(), description=description)
    traces = build_extraction_trace_records(
        old_result,
        user_id=user_id,
        execution_id=f"reparse-guard:{stmt.id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    record = await persist_statement_extraction_result(
        db, statement=stmt, result=old_result, source_trace_record_id=traces[0].record_id
    )
    txn = await add_txn(db, stmt, txn_date=date(2025, 1, 11), description=description, amount=amount, direction="OUT")
    return stmt, txn, record.payload


async def test_AC_extraction_transaction_identity_6_reparse_leg_and_posted_guards(db, test_user):
    stmt_leg, txn_leg, old_payload_leg = await _stmt_with_txn(
        db, test_user.id, "reparse_leg", description="Credit Card Repayment", amount=Decimal("1200.00")
    )
    changed_payload = _result("b" * 64, description="Card repayment 2").to_payload()
    matches = await post_named_transfer_legs(
        db,
        user_id=test_user.id,
        named=[NamedTransfer(transaction=txn_leg, category="CARD_REPAYMENT", score=92)],
        base_currency="SGD",
    )
    leg = (await db.execute(select(JournalEntry).where(JournalEntry.source_id == txn_leg.id))).scalar_one()
    assert len(matches) == 1 and leg.status is JournalEntryStatus.RECONCILED
    await _check_reparse_identity_conflicts(
        db, test_user.id, stmt_leg.file_hash, None, new_result_payload=old_payload_leg
    )
    with pytest.raises(TransactionIdentityReviewRequired, match="Changed posted source"):
        await _check_reparse_identity_conflicts(
            db, test_user.id, stmt_leg.file_hash, None, new_result_payload=changed_payload
        )

    stmt_free, _, _ = await _stmt_with_txn(
        db, test_user.id, "reparse_free", description="Lunch", amount=Decimal("5.00")
    )
    await _check_reparse_identity_conflicts(
        db, test_user.id, stmt_free.file_hash, None, new_result_payload=changed_payload
    )

    stmt_posted, txn_posted, _ = await _stmt_with_txn(
        db, test_user.id, "reparse_posted_entry", description="Lunch", amount=Decimal("5.00")
    )
    await JournalEntryFactory.create_balanced_async(
        db,
        test_user.id,
        amount=Decimal("5.00"),
        source_type=JournalEntrySourceType.USER_CONFIRMED,
        source_id=txn_posted.id,
        status=JournalEntryStatus.POSTED,
    )
    with pytest.raises(TransactionIdentityReviewRequired, match="Changed posted source"):
        await _check_reparse_identity_conflicts(
            db, test_user.id, stmt_posted.file_hash, None, new_result_payload=changed_payload
        )
