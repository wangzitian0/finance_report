from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import UploadFile
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import JournalEntrySourceType, SqlTraceRecordRepository, TraceEmitter, canonical_json_digest
from src.audit.orm import TraceRecordRow
from src.composition import compose_statement_ingestion_use_case, compose_statement_posting_dependencies
from src.database import create_session_maker_from_db
from src.extraction import (
    ActiveRunExists,
    BankStatementStatus,
    DocumentSource,
    DocumentStatus,
    DocumentType,
    EconomicIntent,
    ExtractedTransactionRow,
    HintsNotApplicable,
    ParseJob,
    RetryableStatementIngestionError,
    RunActorKind,
    RunHints,
    RunKind,
    RunState,
    RunTrigger,
    Stage1Status,
    StaleRun,
    StatementIngestionStatus,
    StatementStatusChanged,
    StatementSummary,
    TransactionDirection,
    UploadedDocument,
    claim_run,
    create_run,
    effective_statement_transaction_filter,
    fail_run,
    finish_run,
    get_known_storage_paths,
    heartbeat_run,
    lock_statement_for_run,
    reap_stale_runs,
    start_user_extract_run,
)
from src.extraction.base.result import (
    ExtractedTransactionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.base.types import RetireStatementCommand
from src.extraction.base.validation import split_multi_account_extraction
from src.extraction.extension import (
    deduplication,
    statement_parsing_supervisor as supervisor,
    statement_runs as runs_module,
)
from src.extraction.extension.custody_binding import resolve_bank_custody
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.extension.extraction_trace import build_extraction_trace_records, extraction_trace_policy_registry
from src.extraction.extension.review_queue import create_entry_from_txn
from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result
from src.extraction.extension.service import ExtractionError, ExtractionService
from src.extraction.extension.source_lifecycle import SourceIdentityCommand, resolve_source_identity, retire_statement
from src.extraction.extension.statement_posting import (
    reconcile_account_statement_chain,
    release_statement_ledger_effects,
    try_auto_post_statement_opening_balance,
)
from src.extraction.extension.statement_validation import (
    _raise_if_balance_chain_invalid,
    resolve_statement_transactions,
    validate_balance_chain,
)
from src.extraction.extension.statement_workflow import reject_statement_workflow
from src.extraction.extension.transaction_classification import (
    CategoryProposal,
    ClassificationPolicy,
    TransactionCategory,
)
from src.extraction.extension.transaction_identity import (
    TransactionIdentityReviewRequired,
    resolve_transaction_identity,
    source_custody_scope,
    versioned_transaction_hash,
)
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.reviewed_statement_envelope import (
    ReviewedStatementEnvelope,
    StatementExtractionResultRecord,
)
from src.extraction.orm.statement_run import StatementRun
from src.ledger import (
    Account,
    AccountType,
    Direction,
    JournalEntry,
    JournalEntryStatus,
    calculate_account_balance,
    list_opening_positions,
    submit_system_journal_entry,
)
from src.ledger.extension.account_service import (
    get_or_create_opening_balance_equity_account,
    get_or_create_unexplained_gap_equity_account,
)
from src.platform import DomainError
from src.pricing import FxRate, PricingError
from src.reporting.extension.balance_sheet import generate_balance_sheet
from src.request_context import RequestContext
from src.routers import statements as statements_router
from src.routers.reconciliation import run_reconciliation, run_stage2_checks
from src.routers.statements import get_review_conflicts
from src.runtime import StorageError
from src.runtime.extension import storage_sweep
from src.schemas.reconciliation import ConsistencyCheckRunRequest, ReconciliationRunRequest
from src.statement_flow import parse_statement_flow
from tests.factories import (
    AccountFactory,
    StatementSummaryFactory,
    UserFactory,
)
from tests.statement_ingestion import (
    anchored_reviewed_posting_inputs,
    parse_and_load_statement_projection,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]
CSV = (
    b"Statement Currency,Date,Description,Debit Amount,Credit Amount\n"
    b"SGD,2026-01-05,Salary,,5000.00\n"
    b"SGD,2026-01-20,Rent,1500.00,\n"
)


class Sleeps:
    """Records the waits of the retry loop so a test does not wait."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class ScriptedService:
    """Raise the scripted error of each call, then parse with the real service."""

    def __init__(self, errors: list[BaseException | None]) -> None:
        self.errors, self.calls, self.real = list(errors), 0, ExtractionService()

    async def extract_document_slices(self, *args, **kwargs):
        self.calls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return await self.real.extract_document_slices(*args, **kwargs)

    async def materialize_extracted_slices(self, *args, **kwargs):
        return await self.real.materialize_extracted_slices(*args, **kwargs)

    async def parse_documents(self, *args, **kwargs):
        self.calls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return await self.real.parse_documents(*args, **kwargs)


class ScriptedLoader:
    """Raise the scripted storage error of each call, then return the source bytes."""

    def __init__(self, errors: list[BaseException | None]) -> None:
        self.errors, self.calls = list(errors), 0

    async def __call__(self, _storage_key: str) -> bytes:
        self.calls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return CSV


class ForbiddenService:
    async def parse_documents(self, *_args, **_kwargs):
        raise AssertionError("the worker called the model for a run that it could not claim")


class RecordingLogger:
    """Stands in for the module logger so cached structlog loggers cannot hide events."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def info(self, event: str, **fields) -> None:
        self.events.append({"event": event, **fields})

    warning = error = debug = info


async def make_account(
    db: AsyncSession,
    user_id: UUID,
    name: str = "Bank",
    type: AccountType = AccountType.ASSET,
    currency: str = "SGD",
    code: str | None = None,
) -> Account:
    account = Account(user_id=user_id, name=name, type=type, currency=currency, code=code)
    db.add(account)
    await db.flush()
    return account


def _use_case(db, service=None, sleeps: Sleeps | None = None, **overrides):
    changes = {"sleep": sleeps or Sleeps(), **overrides}
    if service is not None:
        changes["extraction_service_factory"] = lambda: service
    return replace(compose_statement_ingestion_use_case(session_maker=create_session_maker_from_db(db)), **changes)


async def _statement_with_run(
    db,
    user,
    *,
    content: bytes = CSV,
    name: str = "wiring.csv",
    hints: RunHints | None = None,
    model: str | None = None,
) -> tuple[UUID, ParseJob]:
    file_hash = hashlib.sha256(content).hexdigest()
    statement = StatementSummaryFactory.build(
        id=uuid4(),
        user_id=user.id,
        account_id=None,
        file_hash=file_hash,
        institution="DBS",
        status=BankStatementStatus.PARSING,
        confidence_score=None,
        balance_validated=None,
    )
    db.add(statement)
    await db.flush()
    run = await create_run(
        db,
        statement_id=statement.id,
        user_id=user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        hints=hints or RunHints(),
        model=model,
    )
    await db.commit()
    return statement.id, ParseJob(
        statement_id=statement.id,
        run_id=run.id,
        filename=name,
        institution="DBS",
        user_id=user.id,
        account_id=None,
        file_hash=file_hash,
        storage_key=f"statements/{name}",
        request_id=f"req-{name}",
    )


async def _runs(db, statement_id: UUID) -> list[StatementRun]:
    return list(
        (
            await db.execute(
                select(StatementRun)
                .where(StatementRun.statement_id == statement_id)
                .order_by(StatementRun.seq)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )


async def _statement(db, statement_id: UUID) -> StatementSummary:
    return await db.scalar(
        select(StatementSummary).where(StatementSummary.id == statement_id).execution_options(populate_existing=True)
    )


async def _count(db, model, *where) -> int:
    return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def _prefect_params(**changes) -> dict[str, str | None]:
    return {
        "statement_id": str(uuid4()),
        "run_id": str(uuid4()),
        "filename": "x.pdf",
        "institution": None,
        "user_id": str(uuid4()),
        "account_id": None,
        "file_hash": "h",
        "storage_key": "statements/x.pdf",
        "request_id": None,
        **changes,
    }


async def get_run(db, run_id) -> StatementRun:
    return await db.scalar(
        select(StatementRun).where(StatementRun.id == run_id).execution_options(populate_existing=True)
    )


async def make_run_statement(db, user, *, status=BankStatementStatus.PARSING, created_at=None) -> StatementSummary:
    statement = StatementSummaryFactory.build(
        id=uuid4(),
        user_id=user.id,
        account_id=None,
        file_hash=f"runs-{uuid4()}",
        institution="DBS",
        status=status,
        confidence_score=None,
        balance_validated=None,
    )
    if created_at is not None:
        statement.created_at = created_at
    db.add(statement)
    await db.commit()
    return statement


async def create_test_run(db, statement, **overrides) -> StatementRun:
    run = await create_run(
        db,
        **{
            "statement_id": statement.id,
            "user_id": statement.user_id,
            "kind": RunKind.EXTRACT,
            "actor_kind": RunActorKind.SYSTEM,
            "trigger": RunTrigger.UPLOAD,
            "hints": RunHints(),
            **overrides,
        },
    )
    await db.commit()
    return run


async def claim_test_run(db, statement, **overrides) -> StatementRun:
    run = await claim_run(db, (await create_test_run(db, statement, **overrides)).id)
    await db.commit()
    return run


async def run_traces(db, statement_id: UUID, run_id: UUID) -> list[TraceRecordRow]:
    return list(
        (
            await db.execute(
                select(TraceRecordRow)
                .where(TraceRecordRow.execution_id == f"statement:{statement_id}:run:{run_id}")
                .order_by(TraceRecordRow.occurred_at)
            )
        ).scalars()
    )


async def make_result_record(db, statement) -> StatementExtractionResultRecord:
    row = StatementExtractionResultRecord(
        user_id=statement.user_id,
        statement_id=statement.id,
        content_digest="a" * 64,
        source_content_digest="b" * 64,
        schema_version="2",
        producer_version="test",
        payload={},
        source_trace_record_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    db.add(row)
    await db.commit()
    return row


def migration_db_url(name: str) -> str:
    return (
        make_url(
            os.environ.get("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/finance_report_test")
        )
        .set(database=name)
        .render_as_string(hide_password=False)
    )


def run_alembic(database_url: str, *arguments: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": database_url, "ENVIRONMENT": "testing"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def run_create_race(maker, statement_id: UUID, user_id: UUID):
    async with maker() as session:
        try:
            run = await create_run(
                session,
                statement_id=statement_id,
                user_id=user_id,
                kind=RunKind.EXTRACT,
                actor_kind=RunActorKind.USER,
                trigger=RunTrigger.RERUN,
                hints=RunHints(),
            )
            await session.commit()
            return run
        except ActiveRunExists as exc:
            await session.rollback()
            return exc


async def run_claim_race(maker, run_id: UUID):
    async with maker() as session:
        try:
            run = await claim_run(session, run_id)
            await session.commit()
            return run
        except StaleRun as exc:
            await session.rollback()
            return exc


async def set_run_timestamps(db, run_id: UUID, **values) -> None:
    await db.execute(update(StatementRun).where(StatementRun.id == run_id).values(**values))
    await db.commit()


def make_classification_policy(**overrides) -> ClassificationPolicy:
    return ClassificationPolicy(
        version=overrides.pop("version", 1),
        effective_from=overrides.pop("effective_from", date(2020, 1, 1)),
        catalog=overrides.pop("catalog", tuple(TransactionCategory)),
        model_version=overrides.pop("model_version", "test-model"),
        auto_apply_threshold=overrides.pop("auto_apply_threshold", 85),
        review_threshold=overrides.pop("review_threshold", 60),
        **overrides,
    )


def stub_proposer(proposals_by_description: dict[str, CategoryProposal | None]):
    calls: list[str] = []

    async def proposer(transactions, policy):
        calls.append("call")
        return [proposals_by_description.get(t.description) for t in transactions]

    proposer.calls = calls
    return proposer


def integrity_payload(**changes) -> dict:
    return {
        "institution": "Synthetic Bank",
        "account_last4": "0001",
        "currency": "SGD",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "100",
        "closing_balance": "110",
        "transactions": [
            {
                "date": "2025-01-02",
                "amount": "10",
                "direction": "IN",
                "currency": "SGD",
                "description": "Synthetic deposit",
            }
        ],
        **changes,
    }


async def integrity_parse(payload, *, db=None, user_id=None, account_id=None, source=None):
    service = ExtractionService()
    service._extract_vision_source = AsyncMock(
        return_value=(payload if isinstance(payload, tuple) else (split_multi_account_extraction(payload), None))
    )
    return await service.parse_document(
        source or DocumentSource.resolve(path=Path("synthetic.pdf"), content=b"synthetic"),
        user_id=user_id or uuid4(),
        account_id=account_id,
        db=db,
    )


# No payload of these tests carries this suffix. `StatementSummaryFactory` takes its suffix from a counter of the
# worker process, and the counter can reach `0001`, the suffix of `integrity_payload` (#3176).
INTEGRITY_SOURCE_LAST4 = "6000"


async def integrity_source(db, user_id, *, account=None, currency="SGD"):
    document = UploadedDocument(
        user_id=user_id,
        file_path=f"synthetic/{uuid4()}.pdf",
        file_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
        original_filename="synthetic.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(document)
    await db.flush()
    summary = StatementSummaryFactory.build(
        user_id=user_id,
        uploaded_document_id=document.id,
        file_hash=document.file_hash,
        account_id=account.id if account else None,
        currency=currency,
        institution="Synthetic Bank",
        account_last4=INTEGRITY_SOURCE_LAST4,
    )
    db.add(summary)
    await db.flush()
    return document, summary


async def integrity_store_result(db, summary, result):
    records = build_extraction_trace_records(
        result,
        user_id=summary.user_id,
        execution_id=f"test:{summary.id}:{result.result_id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(records)
    return await persist_statement_extraction_result(
        db, statement=summary, result=result, source_trace_record_id=records[0].record_id
    )


async def integrity_upsert(db, user_id, document, *, currency="SGD"):
    txn_date, amount, direction, description, balance_after = (
        date(2025, 1, 2),
        Decimal("10"),
        TransactionDirection.IN,
        "Synthetic deposit",
        Decimal("110"),
    )
    row = ExtractedTransactionRow(
        user_id=user_id,
        txn_date=txn_date,
        amount=amount,
        direction=direction.value,
        description=description,
        reference=None,
        currency=currency,
        currency_unresolved=False,
        balance_after=balance_after,
        occurrence_index=0,
        dedup_hash=DeduplicationService.calculate_transaction_hash(
            user_id, txn_date, amount, direction, description, balance_after=balance_after
        ),
    )
    return await DeduplicationService().upsert_scoped_atomic_transaction(
        db=db, row=row, source_doc_id=document.id, source_doc_type=DocumentType.BANK_STATEMENT
    )


async def integrity_legacy_txn(db, user_id, document, currency="SGD", description="Synthetic deposit"):
    old = AtomicTransaction(
        user_id=user_id,
        txn_date=date(2025, 1, 2),
        amount=Decimal("10"),
        direction=TransactionDirection.IN,
        description=description,
        currency=currency,
        balance_after=Decimal("110"),
        dedup_hash=DeduplicationService.calculate_transaction_hash(
            user_id, date(2025, 1, 2), Decimal("10"), TransactionDirection.IN, description, balance_after=Decimal("110")
        ),
        source_documents=[{"doc_id": str(document.id), "doc_type": "bank_statement"}],
    )
    db.add(old)
    await db.flush()
    return old


async def effective_txn_ids(db, user_id: UUID, scope: UUID | None = None) -> set[UUID]:
    return set(
        (
            await db.scalars(select(AtomicTransaction.id).where(effective_statement_transaction_filter(user_id, scope)))
        ).all()
    )


def custody_payload(**changes) -> dict:
    return {
        "institution": "DBS",
        "account_last4": "2468",
        "currency": "SGD",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "opening_balance": "1000",
        "closing_balance": "1100",
        "transactions": [
            {
                "date": "2026-01-10",
                "description": "Synthetic receipt",
                "amount": "100",
                "direction": "IN",
                "currency": changes.get("currency", "SGD"),
                "balance_after": "1100",
            }
        ],
        **changes,
    }


async def custody_parse(db, uid, *, account_id=None, **changes):
    service = ExtractionService()
    service._extract_vision_source = AsyncMock(
        return_value=(split_multi_account_extraction(custody_payload(**changes)), None)
    )
    _, statement, _ = await parse_and_load_statement_projection(
        service,
        db=db,
        user_id=uid,
        institution=None,
        source=DocumentSource.resolve(path=Path("synthetic-custody.pdf"), content=uuid4().bytes),
        account_id=account_id,
    )
    await db.commit()
    return statement


async def custody_history(db, uid, account, *, corrupt=False):
    source = DocumentSource.resolve(path=Path("synthetic-history.pdf"), content=uuid4().bytes)
    service = ExtractionService()
    service._extract_vision_source = AsyncMock(return_value=(split_multi_account_extraction(custody_payload()), None))
    result = await service.parse_document(source, user_id=uid, account_id=account.id)
    document = UploadedDocument(
        user_id=uid,
        file_path=str(source.path),
        file_hash=source.content_hash,
        original_filename=source.filename,
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(document)
    await db.flush()
    summary = StatementSummary(
        user_id=uid,
        uploaded_document_id=document.id,
        file_hash=document.file_hash,
        account_id=account.id,
        institution="DBS",
        account_last4="2468",
        currency="SGD",
        status=BankStatementStatus.PARSED,
    )
    db.add(summary)
    await db.flush()
    await integrity_store_result(db, summary, result)
    if corrupt:
        summary.account_last4 = "9999"
    await db.commit()
    return summary


def lifecycle_summary(user_id: UUID, *, file_hash: str, uploaded_document_id: UUID | None = None) -> StatementSummary:
    return StatementSummary(
        user_id=user_id,
        uploaded_document_id=uploaded_document_id,
        file_hash=file_hash,
        institution="Example Bank",
        currency="SGD",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("0.00"),
        status=BankStatementStatus.PARSED,
        stage1_status=Stage1Status.PENDING_REVIEW,
    )


def lifecycle_document(user_id: UUID, *, file_hash: str) -> UploadedDocument:
    return UploadedDocument(
        user_id=user_id,
        file_path=f"statements/{file_hash}.pdf",
        file_hash=file_hash,
        original_filename="statement.pdf",
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )


def lifecycle_atomic(
    user_id: UUID, document_id: UUID, *, currency: str, direction: TransactionDirection, amount: str
) -> AtomicTransaction:
    return AtomicTransaction(
        user_id=user_id,
        txn_date=date(2026, 6, 15),
        description=f"{currency} movement {uuid4().hex}",
        amount=Decimal(amount),
        direction=direction,
        currency=currency,
        dedup_hash=uuid4().hex + uuid4().hex,
        source_documents=[{"doc_id": str(document_id), "doc_type": "bank_statement"}],
    )


def lifecycle_identity(user_id: UUID, *, file_hash: str) -> SourceIdentityCommand:
    return SourceIdentityCommand(
        user_id=user_id,
        file_path=f"statements/{file_hash}.pdf",
        file_hash=file_hash,
        original_filename="statement.pdf",
        document_type=DocumentType.BANK_STATEMENT,
        extraction_metadata={"producer": "acceptance"},
    )


def lifecycle_source_result(source_digest: str, *, with_fact: bool = True) -> StatementExtractionResult:
    facts = (
        ExtractedTransactionFact(
            fact_id="row-1",
            transaction_date=date(2026, 6, 15),
            description="typed source fact",
            amount=Decimal("1.00"),
            direction="IN",
            currency="SGD",
            balance_after=None,
            confidence=Decimal("0.90"),
        ),
    )
    return StatementExtractionResult.create(
        producer_version="acceptance@1",
        source_content_digest=source_digest,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="Example Bank",
        account_last4="1234",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        balances=(),
        transactions=facts if with_fact else (),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=None,
        warnings=(),
        review_reasons=("source facts require confirmation",),
        provenance=SourceProvenance(
            intake_mode="csv", method=ExtractionMethod.DETERMINISTIC, provider="acceptance", model="acceptance@1"
        ),
        statement_currency=None,
    )


async def lifecycle_history_fixture(db: AsyncSession, user_id: UUID) -> tuple[StatementSummary, UploadedDocument]:
    account = Account(user_id=user_id, name="Source history account", type=AccountType.ASSET, currency="SGD")
    document = lifecycle_document(user_id, file_hash=f"history-{uuid4().hex}")
    db.add_all([account, document])
    await db.flush()
    statement = lifecycle_summary(user_id, file_hash=document.file_hash, uploaded_document_id=document.id)
    db.add(statement)
    await db.flush()
    typed_result = lifecycle_source_result("2" * 64, with_fact=False)
    source_result = StatementExtractionResultRecord(
        user_id=user_id,
        statement_id=statement.id,
        content_digest=typed_result.content_digest,
        source_content_digest=typed_result.source_content_digest,
        schema_version=typed_result.schema_version,
        producer_version=typed_result.producer_version,
        payload=typed_result.to_payload(),
        source_trace_record_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    db.add(source_result)
    await db.flush()
    statement.current_extraction_result_id = source_result.id
    db.add(
        ReviewedStatementEnvelope(
            user_id=user_id,
            statement_id=statement.id,
            source_result_id=source_result.id,
            account_id=account.id,
            currency="SGD",
            period_start=statement.period_start,
            period_end=statement.period_end,
            opening_balance=Decimal("0.00"),
            closing_balance=Decimal("0.00"),
            rationale="Confirmed from source",
            command_digest="3" * 64,
            review_trace_record_id=uuid4(),
            supersedes_id=None,
            created_at=datetime.now(UTC),
        )
    )
    db.add(lifecycle_atomic(user_id, document.id, currency="SGD", direction=TransactionDirection.IN, amount="1.00"))
    await db.flush()
    return statement, document


async def run_two_session_barrier(maker, work):
    start, ready, lock = asyncio.Event(), 0, asyncio.Lock()

    async def barrier() -> None:
        nonlocal ready
        async with lock:
            ready += 1
            if ready == 2:
                start.set()
        await start.wait()

    async def worker():
        async with maker() as session:
            return await work(session, barrier)

    return await asyncio.wait_for(asyncio.gather(worker(), worker()), timeout=10)


async def make_approved_statement(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID,
    *,
    institution: str = "DBS",
    last4: str = "8888",
    currency: str = "SGD",
    opening: str,
    closing: str,
    start: date,
    end: date,
    manual_opening: str | None = None,
    uploaded_document_id: UUID | None = None,
) -> StatementSummary:
    stmt = StatementSummaryFactory.build(
        user_id=user_id,
        uploaded_document_id=uploaded_document_id,
        account_id=account_id,
        institution=institution,
        account_last4=last4,
        currency=currency,
        opening_balance=Decimal(opening),
        manual_opening_balance=Decimal(manual_opening) if manual_opening is not None else None,
        closing_balance=Decimal(closing),
        period_start=start,
        period_end=end,
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt)
    await db.flush()
    return stmt


async def post_system_entry(
    db: AsyncSession,
    user_id: UUID,
    *,
    debit_id: UUID,
    credit_id: UUID,
    amount: str,
    entry_date: date,
    memo: str,
    currency: str = "SGD",
    fx_rate: Decimal | None = None,
    operation: str = "statement-posting",
    source_type: JournalEntrySourceType | None = None,
    source_id: UUID | None = None,
) -> None:
    extra = {"fx_rate": fx_rate} if fx_rate is not None else {}
    kwargs = {"source_type": source_type, "source_id": source_id} if source_type is not None else {}
    await submit_system_journal_entry(
        db,
        user_id=user_id,
        entry_date=entry_date,
        memo=memo,
        lines_data=[
            {
                "account_id": debit_id,
                "direction": Direction.DEBIT,
                "amount": Decimal(amount),
                "currency": currency,
                **extra,
            },
            {
                "account_id": credit_id,
                "direction": Direction.CREDIT,
                "amount": Decimal(amount),
                "currency": currency,
                **extra,
            },
        ],
        base_currency="SGD",
        operation=operation,
        **kwargs,
    )


async def assert_bs_asset(
    db: AsyncSession, user_id: UUID, *, as_of_date: date, currency: str, account_id: UUID, expected: Decimal
) -> None:
    bs = await generate_balance_sheet(db, user_id, as_of_date=as_of_date, currency=currency)
    assert (
        bs["is_balanced"] is True
        and next(a["amount"] for a in bs["assets"] if a["account_id"] == account_id) == expected
    )


async def verify_runs_migration_backfill() -> None:
    name = f"fr_2994_9_{uuid4().hex[:12]}"
    admin = create_engine(migration_db_url("postgres").replace("+asyncpg", ""), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    database_url = migration_db_url(name)
    engine = create_engine(database_url.replace("+asyncpg", ""))
    user_id, updated_at, created_at = (
        uuid4(),
        datetime(2026, 11, 10, 6, 30, tzinfo=UTC),
        datetime(2026, 11, 10, 6, 0, tzinfo=UTC),
    )
    statements = {status: [uuid4(), uuid4()] for status in ("parsing", "parsed", "uploaded")}
    try:
        run_alembic(database_url, "upgrade", "0073_stmt_gin_trace_trig_perf")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, ai_settings, created_at, updated_at) VALUES (:id, :email, 'generated-hash', CAST('{}' AS jsonb), NOW(), NOW())"
                ),
                {"id": user_id, "email": f"migration-{user_id.hex}@example.test"},
            )
            for status, ids in statements.items():
                for sid in ids:
                    conn.execute(
                        text(
                            "INSERT INTO statement_summaries (id, user_id, file_hash, institution, status, created_at, updated_at) VALUES (:id, :user_id, :file_hash, 'DBS', CAST(:status AS statement_summary_status_enum), :created_at, :updated_at)"
                        ),
                        {
                            "id": sid,
                            "user_id": user_id,
                            "file_hash": sid.hex,
                            "status": status,
                            "created_at": created_at,
                            "updated_at": updated_at,
                        },
                    )
        run_alembic(database_url, "upgrade", "0074_statement_runs")
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT statement_id, user_id, seq, kind::text, state::text, actor_kind::text, trigger::text, hints, heartbeat_at, started_at, requested_at, finished_at, parent_run_id, extraction_result_id, result_summary, error_code, error_message FROM statement_runs"
                )
            ).all()
            assert {r.statement_id for r in rows} == set(statements["parsing"]) and len(rows) == 2
            for r in rows:
                assert (
                    r.user_id,
                    r.seq,
                    r.kind,
                    r.state,
                    r.actor_kind,
                    r.trigger,
                    r.hints,
                    r.heartbeat_at,
                    r.started_at,
                    r.requested_at,
                    r.finished_at,
                    r.parent_run_id,
                    r.extraction_result_id,
                    r.result_summary,
                    r.error_code,
                    r.error_message,
                ) == (
                    user_id,
                    1,
                    "extract",
                    "running",
                    "system",
                    "backfill",
                    {},
                    updated_at,
                    updated_at,
                    created_at,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            assert {
                r[0]
                for r in conn.execute(
                    text("SELECT typname FROM pg_type WHERE typtype = 'e' AND typname LIKE 'statement\\_run\\_%'")
                )
            } == {
                "statement_run_kind_enum",
                "statement_run_state_enum",
                "statement_run_actor_kind_enum",
                "statement_run_trigger_enum",
            }
        insert_run = text(
            "INSERT INTO statement_runs (id, statement_id, user_id, seq, kind, state, actor_kind, trigger, hints, requested_at) VALUES (gen_random_uuid(), :statement_id, :user_id, :seq, 'extract', :state, 'user', 'rerun', CAST('{}' AS jsonb), NOW())"
        )
        for sid, seq, state, fails in (
            (statements["parsing"][0], 2, "requested", True),
            (statements["parsed"][0], 1, "requested", False),
            (statements["parsed"][0], 1, "failed", True),
            (statements["parsed"][0], 2, "failed", False),
        ):
            if fails:
                with pytest.raises(IntegrityError), engine.begin() as conn:
                    conn.execute(insert_run, {"statement_id": sid, "user_id": user_id, "seq": seq, "state": state})
            else:
                with engine.begin() as conn:
                    conn.execute(insert_run, {"statement_id": sid, "user_id": user_id, "seq": seq, "state": state})
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM statement_summaries WHERE id = :id"), {"id": statements["parsed"][0]})
            assert (
                conn.execute(
                    text("SELECT count(*) FROM statement_runs WHERE statement_id = :id"),
                    {"id": statements["parsed"][0]},
                ).scalar_one()
                == 0
            )
        run_alembic(database_url, "downgrade", "0073_stmt_gin_trace_trig_perf")
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT to_regclass('statement_runs')")).scalar_one(),
                conn.execute(
                    text("SELECT count(*) FROM pg_type WHERE typtype = 'e' AND typname LIKE 'statement\\_run\\_%'")
                ).scalar_one(),
                conn.execute(text("SELECT count(*) FROM statement_summaries")).scalar_one(),
            ) == (None, 0, 5)
        run_alembic(database_url, "upgrade", "0074_statement_runs")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM statement_runs")).scalar_one() == 2
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


async def verify_reaper_threshold_case(db, test_user, mode: str) -> None:
    now, stale_after = datetime(2026, 11, 12, 8, 0, tzinfo=UTC), timedelta(minutes=5)
    if mode == "heartbeat":
        old, fresh, at_threshold, never_claimed, finished = (
            await claim_test_run(db, await make_run_statement(db, test_user)),
            await claim_test_run(db, await make_run_statement(db, test_user)),
            await claim_test_run(db, await make_run_statement(db, test_user)),
            await create_test_run(db, await make_run_statement(db, test_user)),
            await claim_test_run(db, await make_run_statement(db, test_user)),
        )
        await finish_run(db, finished.id)
        for run, values in (
            (old, {"heartbeat_at": now - timedelta(minutes=6)}),
            (fresh, {"heartbeat_at": now - timedelta(minutes=2)}),
            (at_threshold, {"heartbeat_at": now - stale_after}),
            (never_claimed, {"requested_at": now - timedelta(minutes=2)}),
            (finished, {"heartbeat_at": now - timedelta(hours=1)}),
        ):
            await set_run_timestamps(db, run.id, **values)
        assert await reap_stale_runs(db, stale_after=stale_after, now=now) == [old.id]
        await db.commit()
        old_row = await get_run(db, old.id)
        assert (
            old_row.state,
            old_row.error_code,
            old_row.finished_at,
            (await get_run(db, fresh.id)).state,
            (await get_run(db, at_threshold.id)).state,
            (await get_run(db, never_claimed.id)).state,
            (await get_run(db, finished.id)).state,
        ) == (
            RunState.FAILED,
            "heartbeat_lost",
            now,
            RunState.RUNNING,
            RunState.RUNNING,
            RunState.REQUESTED,
            RunState.SUCCEEDED,
        )
        assert await reap_stale_runs(db, stale_after=stale_after, now=now) == []
        return
    unclaimed, fresh, at_threshold, long_running = (
        await create_test_run(db, await make_run_statement(db, test_user)),
        await create_test_run(db, await make_run_statement(db, test_user)),
        await create_test_run(db, await make_run_statement(db, test_user)),
        await claim_test_run(db, await make_run_statement(db, test_user)),
    )
    for run, values in (
        (unclaimed, {"requested_at": now - timedelta(minutes=6)}),
        (fresh, {"requested_at": now - timedelta(minutes=2)}),
        (at_threshold, {"requested_at": now - stale_after}),
        (long_running, {"requested_at": now - timedelta(hours=1), "heartbeat_at": now - timedelta(minutes=1)}),
    ):
        await set_run_timestamps(db, run.id, **values)
    assert await reap_stale_runs(db, stale_after=stale_after, now=now) == [unclaimed.id]
    await db.commit()
    reaped = await get_run(db, unclaimed.id)
    assert (
        reaped.state,
        reaped.error_code,
        reaped.started_at,
        reaped.finished_at,
        (await get_run(db, fresh.id)).state,
        (await get_run(db, at_threshold.id)).state,
        (await get_run(db, long_running.id)).state,
    ) == (RunState.FAILED, "claim_timeout", None, now, RunState.REQUESTED, RunState.REQUESTED, RunState.RUNNING)
    records = {r.assertion_id: r for r in await run_traces(db, unclaimed.statement_id, unclaimed.id)}
    assert set(records) == {"extract.requested", "extract.failed"} and (
        records["extract.failed"].reason_code,
        records["extract.failed"].occurred_at,
    ) == ("run_failed.claim_timeout", now)


async def verify_worker_retry_reaper_and_user_start(db, db_engine, test_user) -> None:
    assert parse_statement_flow.retries == 0 and db_engine.sync_engine.hide_parameters is True
    c1, c2, c3, c4 = (CSV.replace(b"Salary", b"Salary" + n) for n in (b"1", b"2", b"3", b"4"))
    _, job_unclaimed = await _statement_with_run(db, test_user, content=c1, name="unclaimed.csv")
    await fail_run(db, job_unclaimed.run_id, error_code="failed_early", error_message="Done")
    await db.commit()
    assert (
        await _use_case(db, ForbiddenService()).execute(job_unclaimed, content=c1)
    ).status is StatementIngestionStatus.RUN_STALE
    sid_retry, job_retry = await _statement_with_run(db, test_user, content=c2, name="retry.csv")
    assert (
        await _use_case(
            db,
            ScriptedService([RetryableStatementIngestionError("tmp1"), RetryableStatementIngestionError("tmp2"), None]),
            sleeps=Sleeps(),
        ).execute(job_retry, content=c2)
    ).status is StatementIngestionStatus.COMPLETED
    assert [r.state for r in await _runs(db, sid_retry) if r.kind is RunKind.EXTRACT] == [
        RunState.FAILED,
        RunState.FAILED,
        RunState.SUCCEEDED,
    ]
    sid_stale, _ = await _statement_with_run(db, test_user, content=c3, name="stale.csv")
    assert (
        await supervisor.reap_stale_parsing_runs(
            create_session_maker_from_db(db), now=datetime.now(UTC) + timedelta(minutes=10)
        )
        >= 1
    )
    assert (await _statement(db, sid_stale)).status is BankStatementStatus.REJECTED
    sid_err, job_err = await _statement_with_run(db, test_user, content=c4, name="err.csv")
    assert (
        await _use_case(db, ScriptedService([ExtractionError("bad pdf")])).execute(job_err, content=c4)
    ).status is StatementIngestionStatus.SOURCE_REJECTED
    assert (await _runs(db, sid_err))[0].state is RunState.FAILED

    uid, parsed_id, loader = (
        test_user.id,
        (await make_run_statement(db, test_user, status=BankStatementStatus.PARSED)).id,
        ScriptedLoader([]),
    )
    for exc_cls, ft, hints, statuses, load_fn, expected_calls in (
        (
            HintsNotApplicable,
            "csv",
            RunHints(keywords=["x"]),
            frozenset({BankStatementStatus.PARSED}),
            lambda: loader("k"),
            0,
        ),
        (StatementStatusChanged, "pdf", RunHints(), frozenset({BankStatementStatus.REJECTED}), lambda: loader("k"), 1),
        (
            StorageError,
            "pdf",
            RunHints(),
            frozenset({BankStatementStatus.PARSED}),
            AsyncMock(side_effect=StorageError("missing")),
            1,
        ),
    ):
        with pytest.raises(exc_cls):
            await start_user_extract_run(
                db,
                statement_id=parsed_id,
                user_id=uid,
                file_type=ft,
                hints=hints,
                allowed_statuses=statuses,
                strict_hints=True,
                load_content=load_fn,
            )
        await db.rollback()
        assert loader.calls == expected_calls
    assert await lock_statement_for_run(db, parsed_id, uid, allowed=frozenset({BankStatementStatus.PARSED})) is not None
    await db.rollback()
    assert isinstance(ParseJob(**{**_prefect_params(), "user_id": uid}), ParseJob)


async def verify_run_transitions_guard(db, test_user) -> None:
    statement = await make_run_statement(db, test_user)
    run = await create_test_run(db, statement)
    with pytest.raises(StaleRun):
        await finish_run(db, run.id)
    assert await heartbeat_run(db, run.id) is False
    await claim_run(db, run.id)
    await db.commit()
    with pytest.raises(StaleRun):
        await claim_run(db, run.id)
    assert await heartbeat_run(db, run.id) is True
    for kw, match in (
        ({"error_code": "Not A Code", "error_message": "x"}, "error_code"),
        ({"error_code": "provider_timeout", "error_message": "x" * 501}, "error_message"),
    ):
        with pytest.raises(ValueError, match=match):
            await fail_run(db, run.id, **kw)
    failed = await fail_run(db, run.id, error_code="provider_timeout", error_message="x" * 500)
    await db.commit()
    assert failed.state is RunState.FAILED and failed.result_summary is None and failed.finished_at is not None
    for late in (
        lambda: claim_run(db, run.id),
        lambda: finish_run(db, run.id),
        lambda: fail_run(db, run.id, error_code="provider_timeout", error_message="again"),
        lambda: claim_run(db, uuid4()),
    ):
        with pytest.raises(StaleRun):
            await late()
    assert await heartbeat_run(db, run.id) is False
    skipped = await fail_run(
        db,
        (await create_test_run(db, statement)).id,
        error_code="dispatch_lost",
        error_message="No worker claimed the run.",
    )
    await db.commit()
    assert (skipped.state, skipped.started_at, skipped.seq) == (RunState.FAILED, None, 2)


async def verify_run_logging_digest(db, test_user, monkeypatch) -> None:
    logs = RecordingLogger()
    monkeypatch.setattr(runs_module, "logger", logs)
    hints = RunHints(keywords=["zebra-keyword", "quartz-keyword"], note="needle-note-text for the model")
    run = await create_test_run(
        db, await make_run_statement(db, test_user), hints=hints, actor_kind=RunActorKind.USER, trigger=RunTrigger.RERUN
    )
    await claim_run(db, run.id)
    await finish_run(db, run.id)
    await db.commit()
    other = await claim_test_run(db, await make_run_statement(db, test_user))
    await fail_run(db, other.id, error_code="provider_timeout", error_message="The model call timed out.")
    await db.commit()
    transitions = [e for e in logs.events if e["event"] == "statement.run.transition"]
    digest = canonical_json_digest(hints.model_dump(mode="json"))
    assert [(e["run_id"], e["state"]) for e in transitions[:3]] == [
        (str(run.id), "requested"),
        (str(run.id), "running"),
        (str(run.id), "succeeded"),
    ]
    assert all(
        set(e) == {"event", "run_id", "kind", "state", "hints_digest", "hint_keyword_count"}
        and (e["kind"], e["hints_digest"], e["hint_keyword_count"]) == ("extract", digest, 2)
        for e in transitions[:3]
    )
    assert (transitions[-1]["state"], transitions[-1]["error_code"]) == ("failed", "provider_timeout") and all(
        t not in str(logs.events) for t in ("zebra-keyword", "quartz-keyword", "needle-note-text")
    )
    with pytest.raises(IntegrityError) as missing:
        await create_run(
            db,
            statement_id=uuid4(),
            user_id=test_user.id,
            kind=RunKind.EXTRACT,
            actor_kind=RunActorKind.USER,
            trigger=RunTrigger.RERUN,
            hints=hints,
        )
    assert "needle-note-text" not in str(missing.value) and "zebra-keyword" not in str(missing.value)


async def verify_reparse_preserves_history(db, test_user, monkeypatch) -> None:
    account = await make_account(db, test_user.id, "Reparse Account")
    document, summary = await integrity_source(db, test_user.id, account=account)
    source = DocumentSource.resolve(
        path=Path(document.file_path),
        content=b"synthetic",
        content_hash=document.file_hash,
        filename=document.original_filename,
    )
    checkpoint = MagicMock()
    monkeypatch.setattr(deduplication.logger, "info", checkpoint)
    first = await integrity_parse(
        integrity_payload(), db=db, user_id=test_user.id, account_id=account.id, source=source
    )
    first_record = await integrity_store_result(db, summary, first)
    old_id = (await resolve_statement_transactions(db, summary))[0].id
    changed = integrity_payload(
        closing_balance="120",
        transactions=[
            {
                "date": "2025-01-02",
                "amount": "20",
                "direction": "IN",
                "currency": "SGD",
                "description": "Synthetic corrected deposit",
            }
        ],
    )
    second = await integrity_parse(changed, db=db, user_id=test_user.id, account_id=account.id, source=source)
    await db.refresh(summary)
    second_record = await integrity_store_result(db, summary, second)
    current = await resolve_statement_transactions(db, summary)
    assert (
        await db.get(AtomicTransaction, old_id) is not None,
        len(current),
        current[0].amount,
        current[0].id != old_id,
        first.result_id != second.result_id,
    ) == (True, 1, Decimal("20"), True, True)
    assert (
        (await db.get(StatementExtractionResultRecord, first_record.id)).payload,
        await db.get(TraceRecordRow, first_record.source_trace_record_id) is not None,
        summary.current_extraction_result_id,
        document.file_path,
    ) == (first.to_payload(), True, second_record.id, str(source.path))
    completion = [c.kwargs for c in checkpoint.call_args_list if c.args == ("Dual write to Layer 2 completed",)]
    assert completion and completion[-1]["statement_summary_id"] == str(summary.id)


async def verify_posted_cannot_be_superseded(db, test_user) -> None:
    account = await make_account(db, test_user.id, "Posted Account")
    document, summary = await integrity_source(db, test_user.id, account=account)
    source = DocumentSource.resolve(
        path=Path(document.file_path), content=b"synthetic", content_hash=document.file_hash
    )
    record = await integrity_store_result(
        db,
        summary,
        await integrity_parse(integrity_payload(), db=db, user_id=test_user.id, account_id=account.id, source=source),
    )
    row = (await resolve_statement_transactions(db, summary))[0]
    decision, counter, anchor, emitter = await anchored_reviewed_posting_inputs(
        db, user_id=test_user.id, transaction=row, intent=EconomicIntent.INCOME
    )
    journal = await create_entry_from_txn(
        db,
        row,
        user_id=test_user.id,
        base_currency="SGD",
        auto_post=True,
        preloaded_bank_account=account,
        disposition=decision,
        counter_account=counter,
        source_decision=anchor,
        trace_emitter=emitter,
    )
    assert journal.status is JournalEntryStatus.POSTED
    replacement = integrity_payload(
        closing_balance="120",
        transactions=[
            {
                "date": "2025-01-02",
                "amount": "20",
                "direction": "IN",
                "currency": "SGD",
                "description": "Synthetic corrected deposit",
            }
        ],
    )
    with pytest.raises(ExtractionError, match="posted.*review|review.*posted"):
        await integrity_parse(replacement, db=db, user_id=test_user.id, account_id=account.id, source=source)
    await db.refresh(summary)
    assert (
        summary.current_extraction_result_id,
        (await resolve_statement_transactions(db, summary))[0].id,
        await _count(db, JournalEntry, JournalEntry.user_id == test_user.id),
    ) == (record.id, row.id, 1)


async def verify_multicurrency_pdf_batches(db, test_user) -> None:
    account = await make_account(db, test_user.id, "MCY Account")
    pdf = canvas.Canvas(output := BytesIO())
    [(pdf.drawString(72, 720, f"Synthetic statement page {page + 1}"), pdf.showPage()) for page in range(6)]
    pdf.save()
    meta = {
        "institution": "Synthetic Bank",
        "account_last4": "0001",
        "currency": "SGD",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "100",
        "closing_balance": "110",
        "balances": [
            {"currency": "SGD", "opening": "100", "closing": "110"},
            {"currency": "USD", "opening": "200", "closing": "200"},
            {"currency": "EUR", "opening": "300", "closing": "320"},
        ],
    }
    first = integrity_payload(
        balances=[
            {"currency": "SGD", "opening": "100", "closing": "110"},
            {"currency": "USD", "opening": "200", "closing": "200"},
        ]
    )
    second = {
        "balances": [{"currency": "EUR", "opening": "300", "closing": "320"}],
        "transactions": [
            {
                "date": "2025-01-03",
                "amount": "20",
                "currency": "EUR",
                "direction": "IN",
                "description": "Synthetic EUR deposit",
            }
        ],
    }
    service = ExtractionService()
    service.api_key = "synthetic-provider-key"

    async def _dispatch_caliber(*args, **kwargs):
        messages = kwargs.get("messages") or (args[0] if args else [])
        prompt_text = " ".join(
            part.get("text", "") for msg in messages for part in (msg.get("content") or []) if isinstance(part, dict)
        )
        if "PAGE CHECKPOINTS CALIBER ONLY" in prompt_text:
            return {"page_checkpoints": []}
        if "PARTIAL DOCUMENT (1/" in prompt_text:
            return first
        if "PARTIAL DOCUMENT (2/" in prompt_text:
            return second
        return meta

    service._extract_json_with_model = AsyncMock(side_effect=_dispatch_caliber)
    source = DocumentSource.resolve(path=Path("synthetic/multicurrency.pdf"), content=output.getvalue())
    result = await service.parse_document(source, user_id=test_user.id, account_id=account.id, db=db)
    summary = await db.scalar(
        select(StatementSummary).where(
            StatementSummary.file_hash == source.content_hash, StatementSummary.user_id == test_user.id
        )
    )
    assert (
        result.balance_validated,
        {b.currency for b in result.balances},
        len(await resolve_statement_transactions(db, summary)),
        service._extract_json_with_model.await_count,
    ) == (True, {"SGD", "USD", "EUR"}, 2, 5)


async def verify_membership_excludes_ambiguous_and_superseded(db, test_user) -> None:
    a1, a2 = await make_account(db, test_user.id, "A1"), await make_account(db, test_user.id, "A2")
    (d1, s1), (d2, s2) = (
        await integrity_source(db, test_user.id, account=a1),
        await integrity_source(db, test_user.id, account=a2),
    )
    legacy = await integrity_legacy_txn(db, test_user.id, d1)
    legacy.source_documents = [*legacy.source_documents, {"doc_id": str(d2.id), "doc_type": "bank_statement"}]
    payload = (await integrity_parse(integrity_payload())).to_payload()
    payload["transactions"][0]["fact_id"] = legacy.dedup_hash
    for s in (s1, s2):
        s.extraction_metadata = {"statement_extraction_result": payload}
    await db.flush()
    assert all([legacy.id not in await effective_txn_ids(db, test_user.id, scope) for scope in (None, s1.id, s2.id)])

    source = DocumentSource.resolve(path=Path(d1.file_path), content=b"synthetic", content_hash=d1.file_hash)
    await integrity_store_result(
        db, s1, await integrity_parse(integrity_payload(), db=db, user_id=test_user.id, account_id=a1.id, source=source)
    )
    old_id = (await resolve_statement_transactions(db, s1))[0].id
    changed = integrity_payload(
        closing_balance="120",
        transactions=[
            {
                "date": "2025-01-02",
                "amount": "20",
                "direction": "IN",
                "currency": "SGD",
                "description": "Synthetic correction",
            }
        ],
    )
    await integrity_store_result(
        db, s1, await integrity_parse(changed, db=db, user_id=test_user.id, account_id=a1.id, source=source)
    )
    new_id = (await resolve_statement_transactions(db, s1))[0].id
    assert all(
        [
            new_id in (ids := await effective_txn_ids(db, test_user.id, scope)) and old_id not in ids
            for scope in (None, s1.id)
        ]
    )
    assert not await effective_txn_ids(db, uuid4())
    standalone = await integrity_legacy_txn(
        db, test_user.id, type("Source", (), {"id": uuid4()})(), description="Synthetic standalone"
    )
    assert standalone.id in await effective_txn_ids(db, test_user.id)


async def verify_identity_rejection_case(db, test_user, failure: str) -> None:
    account = await AccountFactory.create_async(db, user_id=test_user.id, currency="SGD")
    document, summary = await integrity_source(db, test_user.id, account=account)
    old = await integrity_legacy_txn(db, test_user.id, document)
    original = (old.id, old.dedup_hash)
    if failure in {"foreign_document", "changed_account", "missing_account"}:
        uid = (await UserFactory.create_async(db)).id if failure == "foreign_document" else test_user.id
        if failure == "missing_account":
            summary.account_id = None
            await db.flush()
        with pytest.raises((ValueError, TransactionIdentityReviewRequired)):
            await source_custody_scope(db, user_id=uid, document_id=document.id, account_id=uuid4())
    else:
        if failure == "malformed_lineage":
            old.source_documents = [{"doc_id": "invalid"}]
        elif failure == "currency_conflict":
            summary.currency = "USD"
        elif failure == "missing_custody":
            summary.account_id = None
        elif failure == "inconsistent_alias":
            db.add(
                AtomicTransactionIdentity(
                    user_id=test_user.id,
                    identity_version="v2",
                    identity_hash=versioned_transaction_hash(old.dedup_hash, "SGD", f"account:{account.id}"),
                    legacy_hash=old.dedup_hash,
                    atomic_txn_id=old.id,
                    currency="USD",
                    custody_scope=f"account:{account.id}",
                )
            )
        await db.flush()
        if failure == "different_currency":
            assert (
                await resolve_transaction_identity(
                    db,
                    user_id=test_user.id,
                    legacy_hash=old.dedup_hash,
                    currency="USD",
                    custody_scope=f"account:{account.id}",
                )
            )[1] is None
        else:
            with pytest.raises(TransactionIdentityReviewRequired):
                await resolve_transaction_identity(
                    db,
                    user_id=test_user.id,
                    legacy_hash=old.dedup_hash,
                    currency="SGD",
                    custody_scope=f"account:{account.id}",
                )
    assert (old.id, old.dedup_hash) == original


async def verify_concurrent_first_custody_imports(db_engine) -> None:
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as db:
        uid = (await UserFactory.create_async(db, email=f"custody-race-{uuid4()}@example.invalid")).id
        await db.execute(
            text(
                "CREATE FUNCTION custody_test_delay() RETURNS trigger AS $$ BEGIN PERFORM pg_sleep(0.1); RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
        )
        await db.execute(
            text(
                "CREATE TRIGGER custody_test_delay BEFORE INSERT ON accounts FOR EACH ROW EXECUTE FUNCTION custody_test_delay()"
            )
        )
        await db.commit()

    async def first():
        async with sessions() as db:
            return (await custody_parse(db, uid)).account_id

    try:
        ids = await asyncio.gather(first(), first())
        assert ids[0] == ids[1]
        async with sessions() as db:
            assert await _count(db, Account, Account.user_id == uid) == 1
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(
                        BankCustodyBinding(
                            user_id=uid, institution="DBS", account_last4="2468", currency="SGD", account_id=ids[0]
                        )
                    )
                    await db.flush()
    finally:
        async with sessions() as db:
            await db.execute(text("DROP TRIGGER custody_test_delay ON accounts"))
            await db.execute(text("DROP FUNCTION custody_test_delay()"))
            await db.commit()


async def verify_real_custody_migration(db, test_user) -> None:
    await db.execute(text("DROP TABLE bank_custody_bindings"))
    spec = importlib.util.spec_from_file_location(
        "custody_migration", BACKEND_DIR / "migrations/versions/0062_bank_custody.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    await db.run_sync(
        lambda s: (
            setattr(migration, "op", Operations(MigrationContext.configure(s.connection()))),
            migration.upgrade(),
        )
    )
    allocation = await resolve_bank_custody(
        db, user_id=test_user.id, institution="DBS", account_last4="2468", currency="SGD"
    )
    await db.commit()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(
                BankCustodyBinding(
                    user_id=test_user.id,
                    institution="DBS",
                    account_last4="2468",
                    currency="SGD",
                    account_id=allocation.account.id,
                )
            )
            await db.flush()
    for stmt, tid in (
        ("DELETE FROM accounts WHERE id = :id", allocation.account.id),
        ("DELETE FROM users WHERE id = :id", test_user.id),
    ):
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.execute(text(stmt), {"id": tid})
    assert await db.scalar(text("SELECT count(*) FROM bank_custody_bindings")) == 1
    with pytest.raises(RuntimeError, match="verified pre-upgrade backup"):
        migration.downgrade()


async def verify_historical_custody_adoption_case(db, test_user, condition: str) -> None:
    owner = (
        await UserFactory.create_async(db, email=f"custody-foreign-{uuid4()}@example.invalid")
        if condition == "foreign"
        else test_user
    )
    account = await make_account(db, owner.id, "Renamed historical account")
    if condition == "foreign":
        with pytest.raises(IntegrityError, match="cross-user account"):
            async with db.begin_nested():
                await custody_history(db, test_user.id, account)
        return
    await custody_history(db, test_user.id, account, corrupt=condition in {"source_mismatch", "source_original"})
    if condition == "ambiguous":
        await custody_history(db, test_user.id, await make_account(db, test_user.id, "Second historical"))
    if condition == "unique":
        assert (await custody_parse(db, test_user.id)).account_id == account.id
    else:
        with pytest.raises(ExtractionError, match="[Hh]istorical|[Aa]mbiguous"):
            await custody_parse(db, test_user.id, account_last4="9999" if condition == "source_mismatch" else "2468")


async def verify_invalid_custody_evidence_case(db, test_user, failure: str) -> None:
    account = await AccountFactory.create_async(db, user_id=test_user.id, currency="SGD")
    summary = await custody_history(db, test_user.id, account)
    if failure == "missing_document":
        summary.uploaded_document_id = None
    elif failure == "brokerage_document":
        (await db.get(UploadedDocument, summary.uploaded_document_id)).document_type = DocumentType.BROKERAGE_STATEMENT
    elif failure in {"invalid_payload", "source_digest", "payload_digest"}:
        orig = await db.get(StatementExtractionResultRecord, summary.current_extraction_result_id)
        rep = StatementExtractionResultRecord(
            user_id=test_user.id,
            statement_id=summary.id,
            content_digest="a" * 64,
            source_content_digest="b" * 64 if failure == "source_digest" else orig.source_content_digest,
            schema_version=orig.schema_version,
            producer_version=orig.producer_version,
            payload={} if failure == "invalid_payload" else orig.payload,
            source_trace_record_id=orig.source_trace_record_id,
            created_at=datetime.now(UTC),
        )
        db.add(rep)
        await db.flush()
        summary.current_extraction_result_id = rep.id
    elif failure == "archived_account":
        account.is_active = False
    await db.flush()
    explicit = (
        await AccountFactory.create_async(db, user_id=test_user.id, currency="SGD")
        if failure == "explicit_conflict"
        else None
    )
    with pytest.raises(ExtractionError):
        await resolve_bank_custody(
            db,
            user_id=test_user.id,
            institution="" if failure == "missing_identity" else "DBS",
            account_last4="2468",
            currency="SGD",
            account_id=explicit.id if explicit else None,
        )


async def verify_reconcile_chain_out_of_order(db, test_user) -> None:
    account, income = (
        await make_account(db, test_user.id, "DBS Multiplier"),
        await make_account(db, test_user.id, "Salary Income", AccountType.INCOME),
    )
    stmt_jun = await make_approved_statement(
        db,
        test_user.id,
        account.id,
        opening="15000.00",
        closing="18000.00",
        start=date(2025, 6, 1),
        end=date(2025, 6, 30),
    )
    await post_system_entry(
        db,
        test_user.id,
        debit_id=account.id,
        credit_id=income.id,
        amount="3000.00",
        entry_date=date(2025, 6, 15),
        memo="June salary",
        operation="test-june-txn",
    )
    await try_auto_post_statement_opening_balance(db, stmt_jun, test_user.id, base_currency="SGD")
    await assert_bs_asset(
        db,
        test_user.id,
        as_of_date=date(2025, 6, 30),
        currency="SGD",
        account_id=account.id,
        expected=Decimal("18000.00"),
    )
    stmt_jan = await make_approved_statement(
        db,
        test_user.id,
        account.id,
        opening="10000.00",
        closing="12000.00",
        start=date(2025, 1, 1),
        end=date(2025, 1, 31),
    )
    await post_system_entry(
        db,
        test_user.id,
        debit_id=account.id,
        credit_id=income.id,
        amount="2000.00",
        entry_date=date(2025, 1, 15),
        memo="Jan salary",
        operation="test-jan-txn",
    )
    await try_auto_post_statement_opening_balance(db, stmt_jan, test_user.id, base_currency="SGD")
    for anchor_date, expected in (
        (date(2025, 1, 1), Decimal("10000.00")),
        (date(2025, 1, 31), Decimal("12000.00")),
        (date(2025, 6, 1), Decimal("15000.00")),
        (date(2025, 6, 30), Decimal("18000.00")),
    ):
        await assert_bs_asset(
            db, test_user.id, as_of_date=anchor_date, currency="SGD", account_id=account.id, expected=expected
        )
    gap_equity = await get_or_create_unexplained_gap_equity_account(db, test_user.id, "SGD")
    assert await calculate_account_balance(db, gap_equity.id, test_user.id) == Decimal("3000.00")
    stmt_feb = await make_approved_statement(
        db,
        test_user.id,
        account.id,
        opening="12000.00",
        closing="13200.00",
        start=date(2025, 2, 1),
        end=date(2025, 2, 28),
    )
    await post_system_entry(
        db,
        test_user.id,
        debit_id=account.id,
        credit_id=income.id,
        amount="1200.00",
        entry_date=date(2025, 2, 15),
        memo="Feb salary",
        operation="test-feb-txn",
    )
    await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=account.id, base_currency="SGD")
    assert await calculate_account_balance(db, gap_equity.id, test_user.id) == Decimal("1800.00")
    await assert_bs_asset(
        db,
        test_user.id,
        as_of_date=date(2025, 2, 28),
        currency="SGD",
        account_id=account.id,
        expected=Decimal("13200.00"),
    )
    await assert_bs_asset(
        db,
        test_user.id,
        as_of_date=date(2025, 6, 30),
        currency="SGD",
        account_id=account.id,
        expected=Decimal("18000.00"),
    )
    await retire_statement(
        db, RetireStatementCommand(statement_id=stmt_feb.id, user_id=test_user.id), base_currency="SGD"
    )
    await assert_bs_asset(
        db,
        test_user.id,
        as_of_date=date(2025, 6, 1),
        currency="SGD",
        account_id=account.id,
        expected=Decimal("15000.00"),
    )
    assert await calculate_account_balance(db, account.id, test_user.id) == Decimal("18000.00")


async def verify_reconcile_chain_retirement_and_fx(db, test_user) -> None:
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=uuid4(), base_currency="SGD")
        is False
    )
    usd_acc, sgd_acc = (
        await make_account(db, test_user.id, "USD Custody", currency="USD"),
        await make_account(db, test_user.id, "SGD Custody"),
    )
    for start, end, bal in (
        (date(2025, 1, 1), date(2025, 1, 31), "1000.00"),
        (date(2025, 3, 1), date(2025, 3, 31), "1500.00"),
    ):
        await make_approved_statement(
            db, test_user.id, usd_acc.id, last4="1234", currency="USD", opening=bal, closing=bal, start=start, end=end
        )
    deps_fail = replace(
        compose_statement_posting_dependencies(),
        fx_rate_provider=AsyncMock(side_effect=[Decimal("1.35"), ValueError("No plug FX")]),
        fx_rate_error=ValueError,
    )
    with pytest.raises(ValueError, match="FX rate required for cross-period gap plug in USD"):
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=usd_acc.id, dependencies=deps_fail)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("src.pricing.get_exchange_rate", AsyncMock(side_effect=PricingError("No rate")))
        with pytest.raises(ValueError, match="FX rate required for cross-period gap plug in USD"):
            await reconcile_account_statement_chain(
                db, user_id=test_user.id, account_id=usd_acc.id, dependencies=None, base_currency="SGD"
            )
    deps_ok = replace(
        compose_statement_posting_dependencies(),
        fx_rate_provider=AsyncMock(return_value=Decimal("1.35")),
        fx_rate_error=ValueError,
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=usd_acc.id, dependencies=deps_ok),
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=usd_acc.id, dependencies=deps_ok),
    ) == (True, False)
    s_jan = await make_approved_statement(
        db,
        test_user.id,
        sgd_acc.id,
        last4="5678",
        opening="1000.00",
        closing="1000.00",
        start=date(2025, 1, 1),
        end=date(2025, 1, 31),
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=sgd_acc.id, base_currency="SGD")
        is True
    )
    s_jan.status = BankStatementStatus.RETIRED
    s_mar = await make_approved_statement(
        db,
        test_user.id,
        sgd_acc.id,
        last4="5678",
        opening="1500.00",
        closing="1500.00",
        start=date(2025, 3, 1),
        end=date(2025, 3, 31),
    )
    s_may = await make_approved_statement(
        db,
        test_user.id,
        sgd_acc.id,
        last4="5678",
        opening="2000.00",
        closing="2000.00",
        start=date(2025, 5, 1),
        end=date(2025, 5, 31),
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=sgd_acc.id, base_currency="SGD")
        is True
    )
    s_mar.status = s_may.status = BankStatementStatus.RETIRED
    await db.flush()
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=sgd_acc.id, base_currency="SGD"),
        await release_statement_ledger_effects(
            db, s_mar, test_user.id, was_approved=True, reason="Statement retired", dependencies=None
        ),
    ) == (True, 0)


async def verify_manual_override_and_lifecycle_guards(db, test_user) -> None:
    acc = await make_account(db, test_user.id, "OCBC 360")
    stmt_manual = await make_approved_statement(
        db,
        test_user.id,
        acc.id,
        institution="OCBC",
        last4="1111",
        opening="2000.00",
        manual_opening="2500.00",
        closing="2500.00",
        start=date(2025, 1, 1),
        end=date(2025, 1, 31),
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=acc.id, base_currency="SGD")
        is True
    )
    assert await calculate_account_balance(db, acc.id, test_user.id) == Decimal("2500.00")
    await reject_statement_workflow(
        db, stmt_manual.id, test_user.id, reason="Dormant statement rejected", base_currency="SGD"
    )
    assert (
        await calculate_account_balance(db, acc.id, test_user.id),
        len(await list_opening_positions(db, user_id=test_user.id, as_of=date.max)),
    ) == (Decimal("0.00"), 0)
    stmt_mar = await make_approved_statement(
        db,
        test_user.id,
        acc.id,
        institution="OCBC",
        last4="1111",
        opening="4000.00",
        closing="4000.00",
        start=date(2025, 3, 1),
        end=date(2025, 3, 31),
    )
    await make_approved_statement(
        db,
        test_user.id,
        acc.id,
        institution="OCBC",
        last4="1111",
        opening="5000.00",
        closing="5000.00",
        start=date(2025, 6, 1),
        end=date(2025, 6, 30),
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=acc.id, base_currency="SGD")
        is True
    )
    gap_eq = await get_or_create_unexplained_gap_equity_account(db, test_user.id, "SGD")
    assert await calculate_account_balance(db, gap_eq.id, test_user.id) == Decimal("1000.00")
    stmt_mar.status = BankStatementStatus.RETIRED
    await db.flush()
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=acc.id, base_currency="SGD"),
        await calculate_account_balance(db, gap_eq.id, test_user.id),
        await calculate_account_balance(db, acc.id, test_user.id),
    ) == (True, Decimal("0.00"), Decimal("5000.00"))


async def verify_foreign_currency_opening_and_retire(db, test_user) -> None:
    db.add_all(
        [
            FxRate(base_currency=b, quote_currency=q, rate=Decimal(r), rate_date=d, source="test")
            for b, q, r, d in (
                ("CNY", "SGD", "0.188304", date(2024, 1, 1)),
                ("CNY", "SGD", "0.190000", date(2024, 2, 1)),
                ("CNY", "SGD", "0.192490", date(2024, 2, 28)),
                ("SGD", "CNY", "5.195075", date(2024, 2, 28)),
                ("CNY", "SGD", "0.195000", date(2024, 3, 1)),
                ("CNY", "SGD", "0.195000", date(2024, 3, 31)),
            )
        ]
    )
    cny_bank, cny_exp = (
        await make_account(db, test_user.id, "CMB Savings", currency="CNY"),
        await make_account(db, test_user.id, "CNY Dining", AccountType.EXPENSE, currency="CNY"),
    )
    doc_jan, doc_mar = (
        UploadedDocument(
            user_id=test_user.id,
            file_path=f"statements/{n}.pdf",
            file_hash=f"{n}_hash_2851",
            original_filename=f"{n}.pdf",
            document_type=DocumentType.BANK_STATEMENT,
            status=DocumentStatus.COMPLETED,
        )
        for n in ("cmb_jan", "cmb_mar")
    )
    db.add_all([doc_jan, doc_mar])
    await db.flush()
    stmt_jan = await make_approved_statement(
        db,
        test_user.id,
        cny_bank.id,
        uploaded_document_id=doc_jan.id,
        institution="CMB",
        currency="CNY",
        opening="38500.00",
        closing="38000.00",
        start=date(2024, 1, 1),
        end=date(2024, 2, 28),
    )
    await make_approved_statement(
        db,
        test_user.id,
        cny_bank.id,
        uploaded_document_id=doc_mar.id,
        institution="CMB",
        currency="CNY",
        opening="40000.00",
        closing="40000.00",
        start=date(2024, 3, 1),
        end=date(2024, 3, 31),
    )
    txn_jan = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2024, 2, 1),
        amount=Decimal("500.00"),
        direction="OUT",
        description="Hotpot Dinner",
        currency="CNY",
        dedup_hash="cmb_jan_txn_2851",
        source_documents=[{"doc_id": str(doc_jan.id), "doc_type": "bank_statement"}],
    )
    db.add(txn_jan)
    await db.flush()
    await post_system_entry(
        db,
        test_user.id,
        debit_id=cny_exp.id,
        credit_id=cny_bank.id,
        amount="500.00",
        entry_date=date(2024, 2, 1),
        memo="Hotpot Dinner",
        currency="CNY",
        fx_rate=Decimal("0.190000"),
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=txn_jan.id,
    )
    assert (
        await reconcile_account_statement_chain(db, user_id=test_user.id, account_id=cny_bank.id, base_currency="SGD")
        is True
    )
    obe = await get_or_create_opening_balance_equity_account(db, test_user.id, "CNY", match_currency=True)
    bs_cny = await generate_balance_sheet(
        db, test_user.id, as_of_date=date(2024, 2, 28), currency="CNY", base_currency="SGD"
    )
    assert (
        obe.currency,
        await calculate_account_balance(db, obe.id, test_user.id),
        bs_cny["is_balanced"],
        bs_cny["total_assets"],
        bs_cny["total_equity"],
        bs_cny["net_income"],
        bs_cny["unrealized_fx_gain_loss"],
        bs_cny["cta_adjustment"],
        [line["name"] for line in bs_cny["equity"]],
    ) == (
        "CNY",
        Decimal("38500.00"),
        True,
        Decimal("38000.00"),
        Decimal("38500.00"),
        Decimal("-500.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        ["Opening Balance Equity"],
    )
    assert (
        await retire_statement(
            db, RetireStatementCommand(statement_id=stmt_jan.id, user_id=test_user.id), base_currency="SGD"
        )
    ).status == BankStatementStatus.RETIRED
    gap_eq = await get_or_create_unexplained_gap_equity_account(db, test_user.id, "CNY")
    bs_mar = await generate_balance_sheet(
        db, test_user.id, as_of_date=date(2024, 3, 31), currency="CNY", base_currency="SGD"
    )
    assert (
        await calculate_account_balance(db, gap_eq.id, test_user.id),
        await calculate_account_balance(db, cny_bank.id, test_user.id),
        bs_mar["is_balanced"],
        bs_mar["total_assets"],
        bs_mar["total_equity"],
        [line["name"] for line in bs_mar["equity"]],
    ) == (
        Decimal("0.00"),
        Decimal("40000.00"),
        True,
        Decimal("40000.00"),
        Decimal("40000.00"),
        ["Opening Balance Equity"],
    )


async def verify_two_sessions_share_identity_and_result(db, db_engine, test_user) -> None:
    maker, command = (
        async_sessionmaker(db_engine, expire_on_commit=False),
        lifecycle_identity(test_user.id, file_hash="concurrent-source-identity"),
    )

    async def id_work(session, barrier):
        await barrier()
        doc, created = await resolve_source_identity(session, command)
        await session.commit()
        return doc.id, created

    first, second = await run_two_session_barrier(maker, id_work)
    assert first[0] == second[0] and sorted((first[1], second[1])) == [False, True]
    async with maker() as v:
        assert (
            await _count(
                v,
                UploadedDocument,
                UploadedDocument.user_id == test_user.id,
                UploadedDocument.file_hash == command.file_hash,
            )
            == 1
        )
    statement, result = (
        lifecycle_summary(test_user.id, file_hash="concurrent-result-identity"),
        lifecycle_source_result("4" * 64),
    )
    db.add(statement)
    await db.commit()

    async def res_work(session, barrier):
        owned = await session.get(StatementSummary, statement.id)
        assert owned is not None
        await barrier()
        rec = await persist_statement_extraction_result(
            session, statement=owned, result=result, source_trace_record_id=uuid4()
        )
        await session.commit()
        return rec.id

    rids = await run_two_session_barrier(maker, res_work)
    assert rids[0] == rids[1]
    async with maker() as v:
        assert (
            await _count(
                v,
                StatementExtractionResultRecord,
                StatementExtractionResultRecord.statement_id == statement.id,
                StatementExtractionResultRecord.content_digest == result.content_digest,
            )
            == 1
        )


async def verify_failure_and_retry_convergence(db, db_engine, test_user, monkeypatch) -> None:
    statement, _ = await lifecycle_history_fixture(db, test_user.id)
    await db.commit()
    maker, cmd = (
        async_sessionmaker(db_engine, expire_on_commit=False),
        RetireStatementCommand(statement_id=statement.id, user_id=test_user.id),
    )
    async with maker() as failed:
        await retire_statement(failed, cmd, base_currency="SGD")
        await failed.flush()
        await failed.rollback()
    async with maker() as verification:
        assert (await verification.get(StatementSummary, statement.id)).status is BankStatementStatus.PARSED
    for _ in range(2):
        async with maker() as s:
            await retire_statement(s, cmd, base_currency="SGD")
            await s.commit()
    async with maker() as v:
        assert await _count(v, StatementSummary, StatementSummary.id == statement.id) == 1

    class FailingThenRecoveringStorage:
        def __init__(self) -> None:
            self.keys, self.delete_attempts = set(), 0

        upload_bytes = lambda self, *, key, **_kwargs: self.keys.add(key)

        def delete_object(self, key: str) -> None:
            self.delete_attempts += 1
            if self.delete_attempts == 1:
                raise StorageError("immediate cleanup unavailable")
            self.keys.remove(key)

    storage, orig_commit = FailingThenRecoveringStorage(), db.commit
    monkeypatch.setattr(statements_router, "StorageService", lambda: storage)
    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("database commit unavailable")))
    upload = UploadFile(filename="failure-convergence.pdf", file=BytesIO(b"source bytes"))
    with pytest.raises(DomainError) as exc:
        await statements_router.upload_statement(
            file=upload, institution="Example Bank", ctx=RequestContext(db, test_user.id)
        )
    await upload.close()
    orphan_key = next(iter(storage.keys))
    monkeypatch.setattr(db, "commit", orig_commit)
    assert (
        exc.value.status_code,
        storage.delete_attempts,
        len(storage.keys),
        await _count(db, UploadedDocument, UploadedDocument.file_path == orphan_key),
    ) == (500, 1, 1, 0)

    session_ctx = type(
        "SessionCtx",
        (),
        {
            "__aenter__": lambda _s: asyncio.sleep(0, result=db),
            "__aexit__": lambda _s, *_a: asyncio.sleep(0, result=False),
        },
    )
    for attr, val in (
        ("StorageService", lambda: storage),
        ("_list_storage_keys", lambda _s: [(orphan_key, datetime.now(UTC) - timedelta(hours=2))]),
    ):
        monkeypatch.setattr(storage_sweep, attr, val)
    monkeypatch.setattr(storage_sweep.settings, "s3_bucket", "acceptance")
    monkeypatch.setattr(storage_sweep.settings, "storage_sweep_grace_period_hours", 1)
    assert (
        await storage_sweep.sweep_orphaned_storage_objects(
            sessionmaker=session_ctx, known_paths_provider=get_known_storage_paths
        )
        == 1
        and storage.keys == set()
    )


async def verify_counterfactual_404_matrix(db, test_user) -> None:
    document = lifecycle_document(test_user.id, file_hash="orphan-currency-counterfactual")
    db.add(document)
    await db.flush()
    statement = lifecycle_summary(test_user.id, file_hash=document.file_hash, uploaded_document_id=document.id)
    statement.currency_balances = [{"currency": "SGD", "opening": "0.00", "closing": "0.00"}]
    db.add(statement)
    db.add(
        lifecycle_atomic(test_user.id, document.id, currency="USD", direction=TransactionDirection.IN, amount="1.00")
    )
    await db.flush()
    validation = await validate_balance_chain(db, statement.id)
    assert next(r for r in validation["per_currency"] if r["currency"] == "USD")["declared_balance"] is False
    with pytest.raises(ValueError, match="currency"):
        _raise_if_balance_chain_invalid(validation)
    await retire_statement(
        db, RetireStatementCommand(statement_id=statement.id, user_id=test_user.id), base_currency="SGD"
    )
    await db.commit()
    ctx = RequestContext(db, test_user.id)
    for call in (
        statements_router.get_statement(statement.id, ctx),
        get_review_conflicts(statement.id, ctx),
        run_stage2_checks(ConsistencyCheckRunRequest(statement_id=statement.id), ctx),
        run_reconciliation(ReconciliationRunRequest(statement_id=statement.id), ctx=ctx),
    ):
        with pytest.raises(DomainError) as exc:
            await call
        assert exc.value.status_code == 404


def verify_no_classify_writer_uninvoked(backend_src: Path, module_path: Path) -> None:
    seam_mod, seams, external_calls, model_callers = (
        "src.extraction.extension.transaction_classification",
        (
            "plan_classification",
            "ask_model",
            "write_answers",
            "settle_drafts",
            "apply_user_transaction_correction",
        ),
        set(),
        {},
    )
    for path in backend_src.rglob("*.py"):
        text_src = path.read_text(encoding="utf-8")
        if path != module_path and any(s in text_src for s in seams):
            nodes = list(ast.walk(ast.parse(text_src)))
            aliases = {
                a.asname or a.name: a.name
                for n in nodes
                if isinstance(n, ast.ImportFrom) and n.module in (seam_mod, "src.extraction")
                for a in n.names
                if a.name in seams
            }
            mods = {
                (a.asname or a.name).split(".")[0]
                for n in nodes
                if isinstance(n, ast.Import)
                for a in n.names
                if a.name == seam_mod
            }
            external_calls |= {
                aliases[n.func.id]
                for n in nodes
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in aliases
            }
            external_calls |= {
                n.func.attr
                for n in nodes
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in seams
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id in mods
            }
        if any(name in text_src for name in ("ask_model", "propose_categories", "_propose_batch")):
            model_callers.setdefault(path.name, set()).update(
                c
                for n in ast.walk(ast.parse(text_src))
                if isinstance(n, ast.Call)
                and (
                    c := n.func.id
                    if isinstance(n.func, ast.Name)
                    else n.func.attr
                    if isinstance(n.func, ast.Attribute)
                    else None
                )
                in ("ask_model", "propose_categories", "_propose_batch")
            )
    assert not [w for w in seams if w not in external_calls] and model_callers == {
        "statement_classification_run.py": {"ask_model"},
        "transaction_classification.py": {"propose_categories", "_propose_batch"},
    }
