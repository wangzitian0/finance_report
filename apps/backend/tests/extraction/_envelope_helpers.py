"""Shared reviewed statement envelope test helpers."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from src.audit import SqlTraceRecordRepository, TraceEmitter
from src.extraction import BankStatementStatus
from src.extraction.base.result import (
    ExtractedTransactionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.extension.extraction_trace import (
    build_extraction_trace_records,
    extraction_trace_policy_registry,
)
from src.extraction.extension.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeCommand,
    confirm_reviewed_statement_envelope,
    persist_statement_extraction_result,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from tests.extraction._statement_run_helpers import make_account


def _missing_source_result(*, source_digest: str, transaction_currency: str = "SGD"):
    return StatementExtractionResult.create(
        producer_version="csv-parser@1",
        source_content_digest=source_digest,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="Example Bank",
        account_last4="1234",
        period_start=None,
        period_end=None,
        balances=(),
        transactions=(
            ExtractedTransactionFact(
                fact_id="row-1",
                transaction_date=date(2026, 1, 2),
                description="Salary",
                amount=Decimal("10.00"),
                direction="IN",
                currency=transaction_currency,
                balance_after=None,
                confidence=Decimal("0.90"),
            ),
        ),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=None,
        warnings=(),
        review_reasons=("source facts require confirmation",),
        provenance=SourceProvenance(
            intake_mode="csv", method=ExtractionMethod.DETERMINISTIC, provider="csv-parser", model="csv-parser@1"
        ),
        statement_currency=None,
    )


def _command(*, account_id, source_result_digest: str, closing: Decimal = Decimal("110.00")):
    return ReviewedStatementEnvelopeCommand(
        source_result_digest=source_result_digest,
        account_id=account_id,
        currency="SGD",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        opening_balance=Decimal("100.00"),
        closing_balance=closing,
        rationale="CSV export omits its statement header and balance summary.",
    )


async def _seed_statement_source_and_account(
    db, test_user, *, source_digest: str, transaction_currency: str | None = "SGD"
):
    statement = StatementSummary(
        user_id=test_user.id,
        file_hash=source_digest,
        institution="Example Bank",
        account_last4="1234",
        currency=None,
        period_start=None,
        period_end=None,
        opening_balance=None,
        closing_balance=None,
        status=BankStatementStatus.PARSED,
    )
    account = await make_account(db, test_user.id, name="Example Bank - SGD", type=AccountType.ASSET)
    db.add(statement)
    await db.flush()
    result = _missing_source_result(source_digest=source_digest, transaction_currency=transaction_currency)
    traces = build_extraction_trace_records(
        result,
        user_id=test_user.id,
        execution_id=f"test:{statement.id}:result:{result.result_id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    source_record = await persist_statement_extraction_result(
        db, statement=statement, result=result, source_trace_record_id=traces[0].record_id
    )
    await db.commit()
    return statement, account, result, source_record


async def _confirm(db, *, user_id, statement_id, command):
    return await confirm_reviewed_statement_envelope(
        db,
        user_id=user_id,
        statement_id=statement_id,
        command=command,
        trace_emitter=TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())),
    )
