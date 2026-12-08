from __future__ import annotations

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.composition import compose_reviewed_disposition_dependencies
from src.extraction import BankStatementStatus, EconomicIntent, TransactionDirection
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.ledger.orm.journal import JournalEntry
from src.platform import ResourceNotFoundError
from src.reconciliation import ReconciliationStatus
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from src.reconciliation.base.errors import ReviewedDispositionError
from src.reconciliation.base.reviewed_disposition import ReviewedDispositionCommand
from src.reconciliation.extension.repository import SqlReconciliationRepository
from src.reconciliation.extension.review_queue import reject_match
from src.reconciliation.extension.reviewed_disposition import submit_reviewed_disposition
from src.request_context import RequestContext
from src.routers.reconciliation import list_unmatched
from tests.factories import AccountFactory, UserFactory, seed_parsed_statement


async def seed(db, user_id):
    bank = await AccountFactory.create_async(db, user_id=user_id, name="Synthetic bank")
    expense = await AccountFactory.create_async(db, user_id=user_id, name="Reviewed expense", type=AccountType.EXPENSE)
    src = await seed_parsed_statement(
        db,
        user_id,
        transactions=[
            {"description": "Synthetic expense", "amount": Decimal("100"), "direction": TransactionDirection.OUT}
        ],
    )
    src.statement.account_id, src.statement.status = bank.id, BankStatementStatus.APPROVED
    txn = src.transactions[0]
    m = ReconciliationMatch(
        atomic_txn_id=txn.id, journal_entry_ids=[], match_score=70, status=ReconciliationStatus.PENDING_REVIEW
    )
    db.add(m)
    await db.commit()
    return (
        txn.id,
        m.id,
        ReviewedDispositionCommand(
            intent=EconomicIntent.EXPENSE,
            counter_account_id=expense.id,
            category="AUDIT",
            rationale="Generated source reviewed",
        ),
    )


async def test_rejected_match_can_be_reviewed_and_active_blocks(db, test_user):
    uid, deps = test_user.id, compose_reviewed_disposition_dependencies(db)
    txn, mid, cmd = await seed(db, uid)
    with pytest.raises(ReviewedDispositionError, match="already has"):
        await submit_reviewed_disposition(
            db, transaction_id=txn, user_id=uid, command=cmd, dependencies=deps, base_currency="SGD"
        )

    await reject_match(db, str(mid), user_id=uid)
    await db.commit()
    assert txn not in {r.id for r in await SqlReconciliationRepository(db).list_pending_transactions(uid)}
    assert txn in {r.id for r in (await list_unmatched(limit=100, offset=0, ctx=RequestContext(db, uid))).items}

    entry = await submit_reviewed_disposition(
        db, transaction_id=txn, user_id=uid, command=cmd, dependencies=deps, base_currency="SGD"
    )
    await db.commit()
    assert entry.source_id == txn and (await db.get(ReconciliationMatch, mid)).status == ReconciliationStatus.REJECTED
    assert txn not in {r.id for r in (await list_unmatched(limit=100, offset=0, ctx=RequestContext(db, uid))).items}


async def test_concurrent_review_after_rejection(db_engine):
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as db:
        uid = (await UserFactory.create_async(db, email=f"recovery-{uuid4()}@example.invalid")).id
        txn, mid, cmd = await seed(db, uid)
        await reject_match(db, str(mid), user_id=uid)
        await db.commit()

    async def post():
        async with sessions() as db:
            entry = await submit_reviewed_disposition(
                db,
                transaction_id=txn,
                user_id=uid,
                command=cmd,
                dependencies=compose_reviewed_disposition_dependencies(db),
                base_currency="SGD",
            )
            await db.commit()
            return entry.id

    ids = await asyncio.gather(post(), post())
    assert ids[0] == ids[1]
    async with sessions() as db:
        assert (
            len((await db.execute(select(JournalEntry.id).where(JournalEntry.source_id == txn))).scalars().all()) == 1
        )
        assert (await db.get(ReconciliationMatch, mid)).status == ReconciliationStatus.REJECTED


@pytest.mark.parametrize("source_state", ["retired", "superseded"])
async def test_historical_source_transactions_are_not_actionable(db, test_user, source_state):
    uid = test_user.id
    txn, mid, cmd = await seed(db, uid)
    await reject_match(db, str(mid), user_id=uid)
    source = await db.scalar(select(StatementSummary).where(StatementSummary.user_id == uid))
    unreviewed = await seed_parsed_statement(db, uid)
    if source_state == "retired":
        source.status = unreviewed.statement.status = BankStatementStatus.RETIRED
    else:
        from datetime import UTC, date, datetime
        from src.audit import SqlTraceRecordRepository, TraceEmitter
        from src.extraction import (
            ExtractedTransactionFact,
            ExtractionMethod,
            SourceProvenance,
            StatementEvidenceType,
            StatementExtractionResult,
            StatementSourceType,
            extraction_trace_policy_registry,
        )
        from src.extraction.extension.extraction_trace import build_extraction_trace_records
        from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result

        for target_stmt, txns in (
            (
                source,
                (
                    ExtractedTransactionFact(
                        fact_id="replacement-only",
                        transaction_date=date(2025, 1, 10),
                        description="Replacement",
                        amount=Decimal("100"),
                        direction="OUT",
                        currency="SGD",
                        balance_after=None,
                        confidence=Decimal("0.95"),
                    ),
                ),
            ),
            (unreviewed.statement, ()),
        ):
            replacement = StatementExtractionResult.create(
                producer_version="extractor@superseded-test",
                source_content_digest="e" * 64,
                source_type=StatementSourceType.BANK,
                evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
                statement_currency="SGD",
                institution="Bank",
                account_last4="0001",
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
                balances=(),
                transactions=txns,
                positions=(),
                confidence=Decimal("0.95"),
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
            traces = build_extraction_trace_records(
                replacement,
                user_id=uid,
                execution_id=f"superseded:{target_stmt.id}",
                occurred_at=datetime.now(UTC),
            )
            await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
            await persist_statement_extraction_result(
                db, statement=target_stmt, result=replacement, source_trace_record_id=traces[0].record_id
            )
    await db.commit()

    ctx = RequestContext(db, uid)
    assert txn not in {r.id for r in (await list_unmatched(limit=100, offset=0, ctx=ctx)).items}
    assert txn not in {r.id for r in (await list_unmatched(statement_id=source.id, limit=100, offset=0, ctx=ctx)).items}
    assert (await db.get(ReconciliationMatch, mid)).status == ReconciliationStatus.REJECTED
    assert {txn, *(r.id for r in unreviewed.transactions)}.isdisjoint(
        r.id for r in await SqlReconciliationRepository(db).list_pending_transactions(uid)
    )
    with pytest.raises(ResourceNotFoundError, match="Transaction not found"):
        await submit_reviewed_disposition(
            db,
            transaction_id=txn,
            user_id=uid,
            command=cmd,
            dependencies=compose_reviewed_disposition_dependencies(db),
            base_currency="SGD",
        )
