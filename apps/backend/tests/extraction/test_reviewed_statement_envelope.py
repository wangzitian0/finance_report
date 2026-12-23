from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError

from src.audit import SqlTraceRecordRepository, TraceEmitter
from src.audit.orm.trace_record import TraceRecordParentRow
from src.database import get_db
from src.deps import DbSession, ReadDbSession
from src.extraction import BankStatementStatus
from src.extraction.base.result import (
    ExtractedPositionFact,
    ExtractedTransactionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementBalanceFact,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.base.reviewed_statement_envelope import supports_reviewed_statement_envelope
from src.extraction.extension.extraction_trace import build_extraction_trace_records, extraction_trace_policy_registry
from src.extraction.extension.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeCommand,
    ReviewedStatementEnvelopeConflict,
    confirm_reviewed_statement_envelope,
    current_reviewed_statement_envelope,
    persist_statement_extraction_result,
)
from src.extraction.extension.statement_contribution import resolve_statement_contribution
from src.extraction.orm.reviewed_statement_envelope import ReviewedStatementEnvelope, StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from tests.extraction._envelope_helpers import (
    _command,
    _confirm,
    _missing_source_result,
    _seed_statement_source_and_account,
)
from tests.extraction._statement_run_helpers import make_account
from tests.factories import UserFactory

pytestmark = pytest.mark.asyncio


async def test_extraction_reviewed_envelope_1_preserves_source_absence_until_typed_command(db, test_user):
    statement, account, result, _ = await _seed_statement_source_and_account(db, test_user, source_digest="a" * 64)
    raw_payload = result.to_payload()
    envelope = await _confirm(
        db,
        user_id=test_user.id,
        statement_id=statement.id,
        command=_command(account_id=account.id, source_result_digest=result.content_digest),
    )
    effective = await current_reviewed_statement_envelope(db, user_id=test_user.id, statement_id=statement.id)
    assert (
        result.to_payload(),
        result.missing_required_facts,
        effective is not None,
        effective.id if effective else None,
        effective.currency if effective else None,
        effective.opening_balance if effective else None,
    ) == (raw_payload, ("statement_currency", "period", "balances"), True, envelope.id, "SGD", Decimal("100.00"))


async def test_extraction_reviewed_envelope_2_rejects_invalid_or_stale_commands_atomically(db, test_user):
    statement, account, result, _ = await _seed_statement_source_and_account(db, test_user, source_digest="b" * 64)
    with pytest.raises(ValueError, match="current source result"):
        await _confirm(
            db,
            user_id=test_user.id,
            statement_id=statement.id,
            command=_command(account_id=account.id, source_result_digest="c" * 64),
        )
    with pytest.raises(ValueError, match="ISO"):
        replace(_command(account_id=account.id, source_result_digest=result.content_digest), currency="SG")
    with pytest.raises(ValueError, match="period_start"):
        ReviewedStatementEnvelopeCommand(
            source_result_digest=result.content_digest,
            account_id=account.id,
            currency="SGD",
            period_start=date(2026, 2, 1),
            period_end=date(2026, 1, 1),
            opening_balance=Decimal("100.00"),
            closing_balance=Decimal("110.00"),
            rationale="Invalid period must never be recorded.",
        )
    with pytest.raises(TypeError, match="finite Decimal"):
        ReviewedStatementEnvelopeCommand(
            source_result_digest=result.content_digest,
            account_id=account.id,
            currency="SGD",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            opening_balance=Decimal("NaN"),
            closing_balance=Decimal("110.00"),
            rationale="Invalid Decimal must never be recorded.",
        )
    with pytest.raises(ValueError, match="must equal closing"):
        await _confirm(
            db,
            user_id=test_user.id,
            statement_id=statement.id,
            command=_command(
                account_id=account.id, source_result_digest=result.content_digest, closing=Decimal("111.00")
            ),
        )

    unsup_stmt, unsup_acct, _, _ = await _seed_statement_source_and_account(
        db, test_user, source_digest="c" * 64, transaction_currency="SGD"
    )
    unsup_res = StatementExtractionResult.create(
        producer_version="brokerage-parser@1",
        source_content_digest="c" * 64,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        institution="Example Broker",
        account_last4="9999",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        balances=(),
        transactions=(),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=None,
        warnings=(),
        review_reasons=("positions missing",),
        provenance=SourceProvenance(
            intake_mode="pdf", method=ExtractionMethod.LIVE_LLM, provider="openrouter", model="m@1"
        ),
        statement_currency="SGD",
    )
    emitter = TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry()))
    unsup_traces = build_extraction_trace_records(
        unsup_res,
        user_id=test_user.id,
        execution_id=f"test:{unsup_stmt.id}:result:{unsup_res.result_id}",
        occurred_at=datetime.now(UTC),
    )
    await emitter.emit_many(unsup_traces)
    await persist_statement_extraction_result(
        db, statement=unsup_stmt, result=unsup_res, source_trace_record_id=unsup_traces[0].record_id
    )
    with pytest.raises(ValueError, match="cannot be confirmed with a cash statement envelope"):
        await _confirm(
            db,
            user_id=test_user.id,
            statement_id=unsup_stmt.id,
            command=_command(account_id=unsup_acct.id, source_result_digest=unsup_res.content_digest),
        )

    other_account = await make_account(
        db, (await UserFactory.create_async(db)).id, name="Other user account", type=AccountType.ASSET
    )
    with pytest.raises(ValueError, match="custody account"):
        await _confirm(
            db,
            user_id=test_user.id,
            statement_id=statement.id,
            command=_command(account_id=other_account.id, source_result_digest=result.content_digest),
        )
    await db.refresh(statement)
    assert (
        await db.scalar(select(func.count()).select_from(ReviewedStatementEnvelope)),
        statement.current_extraction_result_id is not None,
        statement.currency,
        statement.opening_balance,
    ) == (0, True, None, None)


async def test_extraction_reviewed_envelope_3_5_7_trace_reparse_and_append_only(db, test_user):
    statement, account, result, source_record = await _seed_statement_source_and_account(
        db, test_user, source_digest="d" * 64
    )
    source_payload = dict(source_record.payload)
    command = _command(account_id=account.id, source_result_digest=result.content_digest)
    envelope = await _confirm(db, user_id=test_user.id, statement_id=statement.id, command=command)
    retry = await _confirm(db, user_id=test_user.id, statement_id=statement.id, command=command)
    parent_ids = set(
        await db.scalars(
            select(TraceRecordParentRow.parent_id).where(
                TraceRecordParentRow.record_id == envelope.review_trace_record_id
            )
        )
    )
    await db.refresh(statement)
    assert (
        envelope.source_result_id,
        envelope.review_trace_record_id is not None,
        source_record.payload == source_payload,
        source_record.source_trace_record_id in parent_ids,
        statement.extraction_metadata,
        statement.currency,
        statement.account_id,
        retry.id,
    ) == (source_record.id, True, True, True, None, "SGD", account.id, envelope.id)
    with pytest.raises(ReviewedStatementEnvelopeConflict):
        await _confirm(
            db,
            user_id=test_user.id,
            statement_id=statement.id,
            command=replace(command, rationale="A different reviewer rationale must not overwrite this fact."),
        )

    reparsed = _missing_source_result(source_digest="f" * 64)
    traces = build_extraction_trace_records(
        reparsed,
        user_id=test_user.id,
        execution_id=f"test:{statement.id}:result:{reparsed.result_id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=statement, result=reparsed, source_trace_record_id=traces[0].record_id
    )
    assert await current_reviewed_statement_envelope(db, user_id=test_user.id, statement_id=statement.id) is None
    successor = await _confirm(
        db,
        user_id=test_user.id,
        statement_id=statement.id,
        command=_command(account_id=account.id, source_result_digest=reparsed.content_digest),
    )
    await db.commit()
    assert successor.supersedes_id == envelope.id

    with pytest.raises(DBAPIError, match="append-only"):
        async with db.begin_nested():
            await db.execute(
                update(StatementExtractionResultRecord)
                .where(StatementExtractionResultRecord.id == source_record.id)
                .values(producer_version="tampered")
            )
    with pytest.raises(DBAPIError, match="append-only"):
        async with db.begin_nested():
            await db.execute(delete(ReviewedStatementEnvelope).where(ReviewedStatementEnvelope.id == envelope.id))


async def test_reviewed_envelope_resolves_missing_transaction_currency(db, test_user):
    """#3254/#3268: confirm_reviewed_statement_envelope resolves missing transaction_currency onto matching Layer-2 rows."""
    from src.extraction.base.source_vocabulary import DocumentStatus, DocumentType, TransactionDirection
    from src.extraction.orm.layer1 import UploadedDocument
    from src.extraction.orm.layer2 import AtomicTransaction

    statement, account, result, _ = await _seed_statement_source_and_account(
        db, test_user, source_digest="e" * 64, transaction_currency=None
    )
    account.currency = "INR"
    assert "transaction_currency" in result.missing_required_facts
    doc = UploadedDocument(
        user_id=test_user.id,
        file_path="statements/icici.pdf",
        original_filename="icici.pdf",
        file_hash="e" * 64,
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(doc)
    await db.flush()
    statement.uploaded_document_id = doc.id
    txn = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 1, 2),
        amount=Decimal("10.00"),
        direction=TransactionDirection.IN,
        description="Salary",
        currency="XXX",
        currency_unresolved=True,
        dedup_hash="row-1",
        source_documents=[{"doc_id": str(doc.id)}],
    )
    db.add(txn)
    await db.flush()

    envelope = await _confirm(
        db,
        user_id=test_user.id,
        statement_id=statement.id,
        command=replace(_command(account_id=account.id, source_result_digest=result.content_digest), currency="INR"),
    )
    await db.refresh(statement)
    await db.refresh(txn)
    assert envelope.currency == "INR"
    assert statement.currency == "INR"
    assert txn.currency == "INR"
    assert txn.currency_unresolved is False
    assert txn.currency_resolved_by == test_user.id
    assert txn.currency_resolved_at is not None


async def test_confirming_one_sibling_statement_leaves_other_sibling_currency_unresolved(db, test_user):
    """#3268: confirming one sibling statement updates only its own unresolved rows, leaving sibling rows untouched."""
    from src.extraction.base.source_vocabulary import DocumentStatus, DocumentType, TransactionDirection
    from src.extraction.orm.layer1 import UploadedDocument
    from src.extraction.orm.layer2 import AtomicTransaction

    doc = UploadedDocument(
        user_id=test_user.id,
        file_path="statements/consolidated.pdf",
        original_filename="consolidated.pdf",
        file_hash="c" * 64,
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(doc)
    await db.flush()

    async def _seed_sibling(*, sub_key: str, last4: str, fact_id: str, account_name: str, currency: str):
        stmt = StatementSummary(
            user_id=test_user.id,
            uploaded_document_id=doc.id,
            file_hash="c" * 64,
            sub_account_key=sub_key,
            institution="Consolidated Bank",
            account_last4=last4,
            currency=None,
            status=BankStatementStatus.PARSED,
        )
        acct = await make_account(db, test_user.id, name=account_name, type=AccountType.ASSET, currency=currency)
        db.add(stmt)
        await db.flush()
        res = StatementExtractionResult.create(
            producer_version="llm@1",
            source_content_digest=("1" if last4 == "1001" else "2") * 64,
            source_type=StatementSourceType.BANK,
            evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
            institution="Consolidated Bank",
            account_last4=last4,
            period_start=None,
            period_end=None,
            balances=(),
            transactions=(
                ExtractedTransactionFact(
                    fact_id=fact_id,
                    transaction_date=date(2026, 1, 2),
                    description=f"Deposit {last4}",
                    amount=Decimal("10.00"),
                    direction="IN",
                    currency=None,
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
                intake_mode="pdf", method=ExtractionMethod.LIVE_LLM, provider="zai", model="glm-5.3-flash"
            ),
            statement_currency=None,
        )
        traces = build_extraction_trace_records(
            res,
            user_id=test_user.id,
            execution_id=f"test:{stmt.id}:result:{res.result_id}",
            occurred_at=datetime.now(UTC),
        )
        await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
        await persist_statement_extraction_result(
            db, statement=stmt, result=res, source_trace_record_id=traces[0].record_id
        )
        return stmt, acct, res

    stmt_hkd, acct_hkd, res_hkd = await _seed_sibling(
        sub_key="", last4="1001", fact_id="fact-hkd-1001", account_name="Consolidated HKD", currency="HKD"
    )
    stmt_usd, _acct_usd, _res_usd = await _seed_sibling(
        sub_key="2002:USD", last4="2002", fact_id="fact-usd-2002", account_name="Consolidated USD", currency="USD"
    )
    txn_hkd = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 1, 2),
        amount=Decimal("10.00"),
        direction=TransactionDirection.IN,
        description="Deposit 1001",
        currency="XXX",
        currency_unresolved=True,
        dedup_hash="fact-hkd-1001",
        source_documents=[{"doc_id": str(doc.id)}],
    )
    txn_usd = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 1, 2),
        amount=Decimal("10.00"),
        direction=TransactionDirection.IN,
        description="Deposit 2002",
        currency="XXX",
        currency_unresolved=True,
        dedup_hash="fact-usd-2002",
        source_documents=[{"doc_id": str(doc.id)}],
    )
    db.add_all([txn_hkd, txn_usd])
    await db.flush()

    await _confirm(
        db,
        user_id=test_user.id,
        statement_id=stmt_hkd.id,
        command=replace(_command(account_id=acct_hkd.id, source_result_digest=res_hkd.content_digest), currency="HKD"),
    )
    await db.refresh(txn_hkd)
    await db.refresh(txn_usd)
    await db.refresh(stmt_usd)
    assert txn_hkd.currency == "HKD" and txn_hkd.currency_unresolved is False
    assert txn_usd.currency == "XXX"
    assert txn_usd.currency_unresolved is True
    assert txn_usd.currency_resolved_by is None
    assert stmt_usd.currency is None


async def test_position_snapshot_missing_institution_can_confirm_reviewed_envelope(db, test_user):
    """#3167: POSITION_SNAPSHOT missing only institution/period accepts reviewed envelope confirmation."""
    user_id = test_user.id
    digest = "e" * 64
    statement = StatementSummary(
        user_id=user_id,
        file_hash=digest,
        institution=None,
        account_last4="8888",
        currency="USD",
        period_start=date(2026, 6, 30),
        period_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("0.00"),
        status=BankStatementStatus.PARSED,
    )
    account = await make_account(db, user_id, name="Interactive Brokers - USD", type=AccountType.ASSET)
    account.currency = "USD"
    db.add(statement)
    await db.flush()

    pos_result = StatementExtractionResult.create(
        producer_version="brokerage-parser@1",
        source_content_digest=digest,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        institution=None,
        account_last4="8888",
        period_start=date(2026, 6, 30),
        period_end=date(2026, 6, 30),
        balances=(),
        transactions=(),
        positions=(
            ExtractedPositionFact(
                fact_id="pos-aapl-1",
                symbol="AAPL",
                quantity=Decimal("10"),
                market_value=Decimal("2000.00"),
                currency="USD",
                confidence=Decimal("0.92"),
            ),
        ),
        confidence=Decimal("0.92"),
        balance_validated=None,
        warnings=(),
        review_reasons=("source is missing required facts: institution",),
        provenance=SourceProvenance(
            intake_mode="pdf", method=ExtractionMethod.LIVE_LLM, provider="openrouter", model="m@1"
        ),
        statement_currency="USD",
    )
    assert pos_result.missing_required_facts == ("institution",)
    assert supports_reviewed_statement_envelope(pos_result) is True

    emitter = TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry()))
    traces = build_extraction_trace_records(
        pos_result,
        user_id=user_id,
        execution_id=f"test:{statement.id}:result:{pos_result.result_id}",
        occurred_at=datetime.now(UTC),
    )
    await emitter.emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=statement, result=pos_result, source_trace_record_id=traces[0].record_id
    )

    command = ReviewedStatementEnvelopeCommand(
        source_result_digest=pos_result.content_digest,
        account_id=account.id,
        currency="USD",
        period_start=date(2026, 6, 30),
        period_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("0.00"),
        institution="Interactive Brokers",
        rationale="Logo states Interactive Brokers on page 1.",
    )
    envelope = await _confirm(db, user_id=user_id, statement_id=statement.id, command=command)
    await db.refresh(statement)
    contribution = await resolve_statement_contribution(db, user_id=user_id, statement_id=statement.id)

    assert envelope.institution == "Interactive Brokers"
    assert statement.institution == "Interactive Brokers"
    assert contribution.is_authoritative is True
    assert contribution.account_id == account.id


async def test_multi_currency_statement_is_not_single_currency_envelope_reviewable():
    """Multi-currency ledgers must never advertise or require a single-currency envelope."""

    def _txn(fact_id: str, currency: str) -> ExtractedTransactionFact:
        return ExtractedTransactionFact(
            fact_id=fact_id,
            transaction_date=date(2026, 1, 2),
            description=f"Transfer {currency}",
            amount=Decimal("10.00"),
            direction="IN",
            currency=currency,
            balance_after=None,
            confidence=Decimal("0.90"),
        )

    def _result(
        *,
        balances: tuple[StatementBalanceFact, ...],
        statement_currency: str | None,
        transactions: tuple[ExtractedTransactionFact, ...],
        balance_validated: bool | None,
        confidence: Decimal,
    ) -> StatementExtractionResult:
        return StatementExtractionResult.create(
            producer_version="llm@1",
            source_content_digest="a" * 64,
            source_type=StatementSourceType.BANK,
            evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
            institution="Silk Road Banking",
            account_last4="0004",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            balances=balances,
            transactions=transactions,
            positions=(),
            confidence=confidence,
            balance_validated=balance_validated,
            warnings=(),
            review_reasons=("multi-currency statement",),
            provenance=SourceProvenance(
                intake_mode="pdf", method=ExtractionMethod.LIVE_LLM, provider="zai", model="glm-5.3-flash"
            ),
            statement_currency=statement_currency,
        )

    single_balance_multi_ccy = _result(
        balances=(StatementBalanceFact(currency="HKD", opening=Decimal("100.00"), closing=Decimal("110.00")),),
        statement_currency="HKD",
        transactions=(_txn("txn-hkd", "HKD"), _txn("txn-usd", "USD")),
        balance_validated=True,
        confidence=Decimal("0.70"),
    )
    missing_balance_multi_ccy = _result(
        balances=(),
        statement_currency=None,
        transactions=(_txn("txn-hkd", "HKD"), _txn("txn-usd", "USD")),
        balance_validated=None,
        confidence=Decimal("0.90"),
    )
    mismatched_single_ccy = _result(
        balances=(StatementBalanceFact(currency="HKD", opening=Decimal("100.00"), closing=Decimal("110.00")),),
        statement_currency="HKD",
        transactions=(_txn("txn-usd", "USD"),),
        balance_validated=True,
        confidence=Decimal("0.70"),
    )

    assert supports_reviewed_statement_envelope(single_balance_multi_ccy) is False
    assert supports_reviewed_statement_envelope(missing_balance_multi_ccy) is False
    assert supports_reviewed_statement_envelope(mismatched_single_ccy) is False


@pytest.mark.no_db
async def test_reviewed_statement_envelope_supports_position_snapshot_needing_promotion_review():
    snapshot = StatementExtractionResult.create(
        producer_version="brokerage-parser@1",
        source_content_digest="f" * 64,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        institution="Moomoo Personal Package",
        account_last4="9001",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        balances=(),
        transactions=(),
        positions=(
            ExtractedPositionFact(
                fact_id="pos-1",
                symbol="AAPL",
                quantity=Decimal("10"),
                market_value=Decimal("2000.00"),
                currency="SGD",
                confidence=Decimal("0.92"),
            ),
        ),
        confidence=Decimal("0.92"),
        balance_validated=None,
        warnings=(),
        review_reasons=("multi-caliber discrepancy",),
        provenance=SourceProvenance(
            intake_mode="pdf", method=ExtractionMethod.LIVE_LLM, provider="zai", model="glm-5.3-flash"
        ),
        statement_currency="SGD",
    )
    assert snapshot.missing_required_facts == ()
    assert supports_reviewed_statement_envelope(snapshot, promoted_authoritative=False) is True
    assert supports_reviewed_statement_envelope(snapshot, promoted_authoritative=True) is False


async def test_db_session_dependency_commits_before_http_response_start():
    """DbSession and ReadDbSession use function scope so commit finishes before HTTP status is sent."""
    from typing import get_args

    assert get_args(DbSession)[1].scope == "function"
    assert get_args(ReadDbSession)[1].scope == "function"

    events: list[str] = []

    async def _fake_db():
        try:
            yield object()
            events.append("commit")
        finally:
            events.append("close")

    app = FastAPI()

    @app.delete("/retire", status_code=204)
    async def _retire(_db: DbSession):
        events.append("handler")

    app.dependency_overrides[get_db] = _fake_db

    async def _asgi_recorder(scope, receive, send):
        async def _send_wrapper(message):
            if message["type"] == "http.response.start":
                events.append(f"response:{message['status']}")
            await send(message)

        await app(scope, receive, _send_wrapper)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_recorder), base_url="http://testserver"
    ) as client:
        response = await client.delete("/retire")

    assert response.status_code == 204
    assert events == ["handler", "commit", "close", "response:204"]
