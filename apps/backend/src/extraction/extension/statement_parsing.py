"""Background task functions for statement parsing."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from infra2_sdk.telemetry import bind_log_context
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import TraceEmitter
from src.config import settings
from src.extraction.base.issue_codes import build_redacted_diagnostics, classify_run_failure_code
from src.extraction.base.validation import READING_PROVEN, AccountExtractionSlice
from src.extraction.base.result import (
    SCHEMA_VERSION,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.base.run_vocabulary import ERROR_MESSAGE_MAX_LENGTH, RunActorKind, RunKind, RunTrigger
from src.extraction.base.source_vocabulary import BankStatementStatus, DocumentStatus, DocumentType, Stage1Status
from src.extraction.base.types import (
    DocumentSource,
    ExtractedTransactionRow,
    ParseJob,
    RetryableStatementIngestionError,
    RunHints,
    StatementIngestionConfigurationError,
    StatementIngestionOutcome,
    StatementIngestionStatus,
    extraction_artifact_dependency_digest,
)
from src.extraction.extension.deduplication import dual_write_layer2
from src.extraction.extension.prompts.statement import (
    PARSING_PROMPT_TEMPLATE_VERSION,
    PROMPT_FILE_TYPES,
    parsing_template_fingerprint,
)
from src.extraction.extension.brokerage_positions import looks_like_brokerage_payload
from src.extraction.extension.brokerage_statement_payload import brokerage_payload_from_extraction_result
from src.extraction.extension.extraction_trace import (
    emit_extraction_traces,
)
from src.extraction.extension.result_contract import build_caliber_observation_result
from src.extraction.extension.reviewed_statement_envelope import (
    persist_caliber_observation_result,
    persist_statement_extraction_result,
)
from src.extraction.extension.service import (
    HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD,
    ExtractionError,
    ExtractionService,
)
from src.extraction.extension.statement_parsing_supervisor import ParseWallClockTimeoutError, parsing_heartbeat
from src.extraction.extension.statement_classification_run import (
    AUTO_APPROVE_CANDIDATE,
    execute_classify_run,
    judge_new_payers,
)
from src.extraction.extension.statement_posting import (
    StatementPostingDependencies,
    is_high_confidence_auto_approve_candidate,
)
from src.extraction.extension.statement_runs import (
    StaleRun,
    claim_run,
    create_run,
    fail_run,
    finish_run,
    heartbeat_run,
    lock_statement_for_run,
)
from src.extraction.extension.statement_summary import summarize_statement_confidence_tiers
from src.extraction.extension.transaction_identity import TransactionIdentityReviewRequired
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.identity import user_exists
from src.llm import LLMError
from src.observability import (
    get_logger,
    record_confidence_tier,
    record_low_confidence_proportion,
    record_statement_parse_outcome,
    safe_error_message,
)
from src.platform import DomainError
from src.runtime import StorageError

logger = get_logger(__name__)
_ORIGINAL_PARSE_DOCUMENTS = ExtractionService.parse_documents

ContentLoader = Callable[[str], Awaitable[bytes]]
ExtractionServiceFactory = Callable[[], ExtractionService]
BrokerageRouter = Callable[..., Awaitable[None]]
Clock = Callable[[], float]
TraceEmitterFactory = Callable[[AsyncSession], TraceEmitter]
Sleep = Callable[[float], Awaitable[None]]

MAX_PARSE_ATTEMPTS = 3
PARSE_RETRY_DELAY_SECONDS = 10


@dataclass(frozen=True, slots=True, kw_only=True)
class StatementIngestionUseCase:
    """Single application boundary for one statement ingestion attempt."""

    session_maker: async_sessionmaker[AsyncSession]
    content_loader: ContentLoader
    extraction_service_factory: ExtractionServiceFactory
    posting_dependencies: StatementPostingDependencies
    brokerage_router: BrokerageRouter
    trace_emitter_factory: TraceEmitterFactory
    clock: Clock
    sleep: Sleep = asyncio.sleep

    def __post_init__(self) -> None:
        for name in (
            "session_maker",
            "content_loader",
            "extraction_service_factory",
            "posting_dependencies",
            "brokerage_router",
            "trace_emitter_factory",
            "clock",
            "sleep",
        ):
            if getattr(self, name) is None:
                raise StatementIngestionConfigurationError(f"Missing statement ingestion dependency: {name}")

    async def execute(self, job: ParseJob, *, content: bytes | None = None) -> StatementIngestionOutcome:
        """Run the job. A retryable error starts a new system run, at most `MAX_PARSE_ATTEMPTS` runs in all."""
        attempt = 1
        while True:
            try:
                outcome = await self._attempt(job, content)
                break
            except RetryableStatementIngestionError as error:
                next_job = await self._end_failed_attempt(job, error, attempt=attempt)
                if next_job is None:
                    await self._ask_for_the_others(job.user_id)
                    raise
                await self.sleep(PARSE_RETRY_DELAY_SECONDS)
                job, attempt = next_job, attempt + 1
        if outcome.status is StatementIngestionStatus.COMPLETED and (
            outcome.classify_run_id is not None or outcome.sibling_classify_run_ids
        ):
            del content
            posted = 0
            for classify_id in ([outcome.classify_run_id] if outcome.classify_run_id is not None else []) + list(
                outcome.sibling_classify_run_ids
            ):
                posted += await execute_classify_run(
                    self.session_maker, run_id=classify_id, posting_dependencies=self.posting_dependencies
                )
            outcome = replace(outcome, auto_posted_count=posted)
        else:
            await self._ask_for_the_others(job.user_id)
        return outcome

    async def _ask_for_the_others(self, user_id: UUID) -> None:
        """The last file of an upload asks for the payers of all of them, also when it could not be read itself."""
        if self.posting_dependencies.rebuild_book is not None:
            await judge_new_payers(self.session_maker, user_id, self.posting_dependencies)

    async def _attempt(self, job: ParseJob, content: bytes | None) -> StatementIngestionOutcome:
        return await _execute_statement_ingestion(
            job=job,
            content=content,
            content_loader=self.content_loader,
            session_maker=self.session_maker,
            extraction_service_factory=self.extraction_service_factory,
            brokerage_router=self.brokerage_router,
            trace_emitter_factory=self.trace_emitter_factory,
            clock=self.clock,
        )

    async def _end_failed_attempt(
        self, job: ParseJob, error: RetryableStatementIngestionError, *, attempt: int
    ) -> ParseJob | None:
        """Fail the run of the attempt. Return the job of the next attempt, or None when the loop stops.

        The loop stops after `MAX_PARSE_ATTEMPTS` attempts, or when the reaper already failed the run.
        The statement stays parsing: the supervisor rejects a parsing statement that has no active run.
        """
        async with self.session_maker() as session:
            # Lock the statement row first, then touch the runs: the order of every writer. Without the lock, the
            # retry insert and the run insert of a user run start wait for each other in the run indexes.
            locked = await lock_statement_for_run(
                session, job.statement_id, job.user_id, allowed=frozenset(BankStatementStatus)
            )
            if locked is None:
                return None  # The statement is gone, and its runs went with it.
            try:
                failed = await fail_run(
                    session,
                    job.run_id,
                    error_code=_run_error_code(type(error).__name__, str(error)),
                    error_message=_run_error_message(str(error)),
                    result_summary={
                        "diagnostics": build_redacted_diagnostics(
                            failure_code=_run_error_code(type(error).__name__, str(error)),
                        )
                    },
                )
            except StaleRun:
                await session.rollback()
                logger.warning("statement.run.retry_stale", run_id=str(job.run_id), statement_id=str(job.statement_id))
                return None
            if attempt >= MAX_PARSE_ATTEMPTS:
                await session.commit()
                return None
            successor = await create_run(
                session,
                statement_id=job.statement_id,
                user_id=job.user_id,
                kind=RunKind.EXTRACT,
                actor_kind=RunActorKind.SYSTEM,
                trigger=RunTrigger.AUTO_RETRY,
                # The retry repeats the request of the failed run: same hints and same model.
                hints=RunHints.model_validate(failed.hints),
                parent_run_id=failed.id,
            )
            await session.commit()
            logger.info(
                "statement.run.retry_scheduled",
                run_id=str(failed.id),
                next_run_id=str(successor.id),
                attempt=attempt,
                delay_seconds=PARSE_RETRY_DELAY_SECONDS,
            )
            return replace(job, run_id=successor.id)


def build_statement_ingestion_use_case(
    *,
    session_maker: async_sessionmaker[AsyncSession],
    content_loader: ContentLoader,
    posting_dependencies: StatementPostingDependencies,
    trace_emitter_factory: TraceEmitterFactory,
) -> StatementIngestionUseCase:
    return StatementIngestionUseCase(
        session_maker=session_maker,
        content_loader=content_loader,
        extraction_service_factory=ExtractionService,
        posting_dependencies=posting_dependencies,
        brokerage_router=route_brokerage_for_review_if_present,
        trace_emitter_factory=trace_emitter_factory,
        clock=time.perf_counter,
    )


def _redacted(message: str | None, *, limit: int = 500) -> str | None:
    return safe_error_message(message, limit=limit) if message else None


def _run_error_message(message: str | None) -> str:
    return (_redacted(message) or "")[:ERROR_MESSAGE_MAX_LENGTH]


def _run_error_code(error_type: str | None, message: str | None = None) -> str:
    """Turn an exception type and redacted message into a stable `StatementRun.error_code`."""
    if error_type == "InvalidHints":
        return "invalid_hints"
    return classify_run_failure_code(error_type=error_type, message=message).value


def _service_diagnostics(service_instance: Any, *, slice_index: int = 0) -> dict[str, Any] | None:
    slices_diag = getattr(service_instance, "last_slice_diagnostics", None)
    if isinstance(slices_diag, list) and 0 <= slice_index < len(slices_diag):
        item = slices_diag[slice_index]
        if isinstance(item, dict):
            return item
    diag = getattr(service_instance, "last_run_diagnostics", None)
    return diag if isinstance(diag, dict) else None


def _count_brokerage_positions(payload: dict[str, Any] | None) -> int | None:
    if not payload:
        return None
    if isinstance(positions := payload.get("positions"), list):
        return len(positions)
    if isinstance(stmt := payload.get("statement"), dict) and isinstance(
        holdings := (stmt.get("holdings") or stmt.get("positions")), list
    ):
        return len(holdings)
    return None


def _append_validation_note(existing: str | None, note: str) -> str:
    return (f"{existing}; {note}" if existing else note)[:500]


def _record_extraction_confidence_metrics(statements: Sequence[StatementSummary]) -> None:
    high, medium, low, low_prop = summarize_statement_confidence_tiers(statements)
    record_confidence_tier(tier="high", stage="extraction", count=high)
    record_confidence_tier(tier="medium", stage="extraction", count=medium)
    record_confidence_tier(tier="low", stage="extraction", count=low)
    if high + medium + low > 0:
        record_low_confidence_proportion(proportion=float(low_prop), source="extraction")


async def route_brokerage_for_review_if_present(
    *,
    summary: StatementSummary,
    db: AsyncSession,
    user_id: UUID,
    filename: str,
    institution: str | None,
    payload: dict[str, Any] | None,
    request_id: str | None = None,
) -> None:
    """Route detected brokerage statement to Stage-1 review without importing positions (#1408)."""
    if not looks_like_brokerage_payload(payload, filename=filename, institution=institution or summary.institution):
        return

    request_id = request_id or str(uuid4())
    broker = (
        (
            payload.get("institution") or (payload.get("statement") or {}).get("institution")
            if isinstance(payload, dict)
            else None
        )
        or institution
        or summary.institution
    )
    parsed_positions = _count_brokerage_positions(payload)
    txns = payload.get("transactions") if isinstance(payload, dict) else None
    if parsed_positions == 0 and isinstance(txns, list) and len(txns) > 0:
        return

    log_ctx = {
        "request_id": request_id,
        "statement_id": str(summary.id),
        "user_id": str(user_id),
    }
    logger.info(
        "statement.brokerage_review_routing.started",
        audit_event="statement.brokerage_review_routing.started",
        phase="brokerage_review_routing_started",
        broker=broker,
        parsed_positions=parsed_positions,
        **log_ctx,
    )
    try:
        if parsed_positions == 0:
            summary.validation_error = _append_validation_note(
                summary.validation_error,
                "Brokerage import skipped: no positions detected in parsed brokerage payload",
            )
        if summary.status == BankStatementStatus.PARSED and summary.stage1_status != Stage1Status.APPROVED:
            summary.stage1_status = Stage1Status.PENDING_REVIEW
        await db.flush()
        logger.info(
            "statement.brokerage_review_routing.completed",
            audit_event="statement.brokerage_review_routing.completed",
            phase="brokerage_review_routing_completed",
            broker=broker,
            parsed_positions=parsed_positions,
            **log_ctx,
        )
    except Exception as exc:
        logger.exception(
            "statement.brokerage_review_routing.failed",
            audit_event="statement.brokerage_review_routing.failed",
            phase="brokerage_review_routing_failed",
            error_type=type(exc).__name__,
            safe_error_message=safe_error_message(str(exc)),
            **log_ctx,
        )
        raise


def _mark_document_failed_unless_completed(document: UploadedDocument) -> None:
    if document.status != DocumentStatus.COMPLETED:
        document.status = DocumentStatus.FAILED


async def _find_document_by_hash(db: AsyncSession, user_id: UUID, file_hash: str) -> UploadedDocument | None:
    return (
        await db.execute(
            select(UploadedDocument).where(UploadedDocument.user_id == user_id, UploadedDocument.file_hash == file_hash)
        )
    ).scalar_one_or_none()


async def _get_or_insert_document(
    db: AsyncSession,
    *,
    user_id: UUID,
    file_hash: str,
    storage_key: str,
    original_filename: str,
    status: DocumentStatus,
) -> tuple[UploadedDocument | None, bool]:
    existing = await _find_document_by_hash(db, user_id, file_hash)
    if existing is not None:
        return existing, False
    doc = UploadedDocument(
        user_id=user_id,
        file_path=storage_key,
        file_hash=file_hash,
        original_filename=original_filename,
        document_type=DocumentType.BANK_STATEMENT,
        status=status,
    )
    try:
        async with db.begin_nested():
            db.add(doc)
            await db.flush()
        return doc, True
    except IntegrityError:
        return await _find_document_by_hash(db, user_id, file_hash), False


async def register_statement_source(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    storage_key: str,
    original_filename: str,
) -> UploadedDocument:
    """Bind an accepted upload to its source artifact before dispatch."""
    document, _ = await _get_or_insert_document(
        db,
        user_id=statement.user_id,
        file_hash=statement.file_hash,
        storage_key=storage_key,
        original_filename=original_filename,
        status=DocumentStatus.UPLOADED,
    )
    if document is None:
        raise RuntimeError("Failed to register uploaded document")
    statement.uploaded_document_id = document.id
    return document


async def _ensure_failed_document_lineage(
    db: AsyncSession,
    statement: StatementSummary,
    *,
    file_hash: str,
    storage_key: str,
    original_filename: str,
) -> None:
    if not await user_exists(db, statement.user_id):
        logger.warning(
            "statement.parse.lineage_skipped_user_deleted",
            statement_id=str(statement.id),
            user_id=str(statement.user_id),
        )
        return
    doc, created = await _get_or_insert_document(
        db,
        user_id=statement.user_id,
        file_hash=file_hash,
        storage_key=storage_key,
        original_filename=original_filename,
        status=DocumentStatus.FAILED,
    )
    if doc is not None:
        if not created:
            _mark_document_failed_unless_completed(doc)
        statement.uploaded_document_id = doc.id


async def handle_parse_failure(
    statement: StatementSummary,
    db: AsyncSession,
    *,
    job: ParseJob | None = None,
    message: str | None,
    phase: str = "unknown",
    progress: int | None = None,
    error_type: str | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> None:
    """Roll back failed parse session, fail the run of the job, and persist REJECTED or PENDING_REVIEW state.

    A run that is no longer active, for example one that the reaper failed, changes nothing.
    """
    request_id = job.request_id if job is not None and job.request_id else str(uuid4())
    statement_id = job.statement_id if job is not None else None
    if statement_id is None:
        try:
            statement_id = statement.id
        except (SQLAlchemyError, AttributeError) as id_exc:
            logger.warning(
                "Could not read statement id before rollback; will retry after rollback",
                original_error=_redacted(message),
                id_error=str(id_exc),
            )
    try:
        await db.rollback()
    except Exception as rollback_exc:  # noqa: BLE001 - best-effort rollback during parse-failure handling
        logger.warning(
            "Rollback failed during parse failure handling",
            statement_id=str(statement_id) if statement_id is not None else None,
            rollback_error=str(rollback_exc),
        )
    if statement_id is None:
        try:
            statement_id = statement.id
        except (SQLAlchemyError, AttributeError) as id_exc:
            logger.error(
                "Could not resolve statement id in parse failure handler",
                original_error=_redacted(message),
                id_error=str(id_exc),
            )
            return
    try:
        # Lock the statement before the run. The reaper and the finalize take the locks in this order too.
        refreshed = await db.get(StatementSummary, statement_id, with_for_update={"key_share": True})
        if refreshed is None:
            logger.error(
                "Statement not found after rollback", statement_id=str(statement_id), reason=_redacted(message)
            )
            return
        if job is not None:
            resolved_error_code = _run_error_code(error_type, message)
            fail_diagnostics = (
                {**diagnostics, "failure_code": diagnostics.get("failure_code") or resolved_error_code}
                if diagnostics is not None
                else build_redacted_diagnostics(failure_code=resolved_error_code)
            )
            try:
                await fail_run(
                    db,
                    job.run_id,
                    error_code=resolved_error_code,
                    error_message=_run_error_message(message),
                    result_summary={"diagnostics": fail_diagnostics},
                )
            except StaleRun:
                await db.rollback()
                logger.warning("statement.run.fail_stale", run_id=str(job.run_id), statement_id=str(statement_id))
                return
        if refreshed.status is not BankStatementStatus.PARSING:
            # The parse no longer owns the statement, for example after an approval. The run ends as failed, and
            # the status, the error and the ledger stay as they are.
            await db.commit()
            logger.warning(
                "statement.parse.failed_status_kept",
                statement_id=str(refreshed.id),
                status=refreshed.status.value,
                error_type=error_type,
            )
            return
        review_required = error_type == TransactionIdentityReviewRequired.__name__
        refreshed.status = BankStatementStatus.PARSED if review_required else BankStatementStatus.REJECTED
        refreshed.stage1_status = Stage1Status.PENDING_REVIEW if review_required else Stage1Status.REJECTED
        refreshed.validation_error = _redacted(message)
        refreshed.confidence_score = 0
        refreshed.balance_validated = False
        if job is not None:
            await _ensure_failed_document_lineage(
                db, refreshed, file_hash=job.file_hash, storage_key=job.storage_key, original_filename=job.filename
            )
        await db.commit()
        logger.warning(
            "statement.parse.failed",
            audit_event="statement.parse.failed",
            request_id=request_id,
            statement_id=str(refreshed.id),
            phase=phase,
            progress=progress,
            error_type=error_type,
            safe_error_message=_redacted(message, limit=300),
        )
        record_statement_parse_outcome(outcome="failure")
        _record_extraction_confidence_metrics((refreshed,))
    except Exception as inner_exc:  # noqa: BLE001 - best-effort failure cleanup must not mask original failure
        logger.exception(
            "Failed to mark statement as rejected",
            statement_id=str(statement_id),
            original_error=_redacted(message),
            inner_error=str(inner_exc),
        )


def _uses_split_extraction(service_instance: Any) -> bool:
    if not hasattr(service_instance, "extract_document_slices"):
        return False
    cls = type(service_instance)
    if cls is ExtractionService:
        return cls.parse_documents is _ORIGINAL_PARSE_DOCUMENTS and "parse_documents" not in getattr(
            service_instance, "__dict__", {}
        )
    return (
        "extract_document_slices" in cls.__dict__
        and "extract_document_slices" not in getattr(service_instance, "__dict__", {})
    ) or ("parse_documents" not in cls.__dict__ and "parse_documents" not in getattr(service_instance, "__dict__", {}))


async def _claim_statement_ingestion_phase(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    job: ParseJob,
    request_id: str,
) -> tuple[StatementIngestionOutcome | None, RunHints | None]:
    statement_id = job.statement_id
    async with session_maker() as session:
        statement = await session.get(StatementSummary, statement_id)
        if not statement:
            logger.error(
                "Statement not found in DB for background parsing",
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return (
                StatementIngestionOutcome(
                    statement_id=statement_id, status=StatementIngestionStatus.STATEMENT_NOT_FOUND
                ),
                None,
            )

        try:
            claimed = await claim_run(session, job.run_id)
            stored_hints = claimed.hints
            await session.commit()
        except StaleRun:
            await session.rollback()
            logger.warning(
                "statement.run.claim_stale",
                run_id=str(job.run_id),
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return (
                StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.RUN_STALE),
                None,
            )

        hints: RunHints | None = None
        try:
            hints = RunHints.model_validate(stored_hints)
        except ValidationError:
            hints = None
        if hints is None:
            await handle_parse_failure(
                statement,
                session,
                job=job,
                message="The stored hints of the run are not valid.",
                phase="hints_validated",
                error_type="InvalidHints",
            )
            return (
                StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED),
                None,
            )
    return None, hints


async def _materialize_non_split_results(
    session: AsyncSession,
    *,
    statement: StatementSummary,
    source_doc: DocumentSource,
    job: ParseJob,
    results: list[StatementExtractionResult],
) -> None:
    """Persist results returned by a sessionless non-split ``parse_documents(..., db=None)`` call."""
    display_filename = job.filename or (source_doc.path.name if source_doc.path else "unknown")
    for idx, res in enumerate(results):
        target = (
            statement
            if idx == 0
            else StatementSummary(
                user_id=job.user_id,
                account_id=None,
                file_hash=job.file_hash,
                sub_account_key=f"slice-{idx}",
            )
        )
        target.institution = res.institution
        target.account_last4 = res.account_last4
        target.period_start = res.period_start
        target.period_end = res.period_end
        target.balance_validated = res.balance_validated
        target.confidence_score = int((res.confidence * Decimal("100")).quantize(Decimal("1")))
        target.validation_error = "; ".join(res.review_reasons) if res.review_reasons else None
        if res.balances:
            primary_bal = res.balances[0]
            target.currency = res.statement_currency or primary_bal.currency
            target.opening_balance = primary_bal.opening
            target.closing_balance = primary_bal.closing
            if len(res.balances) > 1:
                target.currency_balances = [
                    {"currency": b.currency, "opening": str(b.opening), "closing": str(b.closing)} for b in res.balances
                ]
        elif res.statement_currency:
            target.currency = res.statement_currency

        is_brokerage = res.source_type is StatementSourceType.BROKERAGE
        is_position_snapshot = is_brokerage and res.evidence_type is StatementEvidenceType.POSITION_SNAPSHOT
        reading_proven = (
            not is_position_snapshot
            and res.balance_validated is True
            and not res.review_reasons
            and not res.missing_required_facts
            and target.confidence_score >= HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD
        )
        if reading_proven and target.account_id is not None:
            target.status = BankStatementStatus.APPROVED
        else:
            target.status = BankStatementStatus.PARSED
            target.stage1_status = Stage1Status.PENDING_REVIEW

        extracted_rows = [
            ExtractedTransactionRow(
                user_id=job.user_id,
                txn_date=fact.transaction_date,
                description=fact.description,
                amount=fact.amount,
                direction=fact.direction,
                reference=None,
                currency=fact.currency or target.currency or "SGD",
                currency_unresolved=fact.currency is None,
                balance_after=fact.balance_after,
                occurrence_index=row_idx,
                dedup_hash=fact.fact_id,
            )
            for row_idx, fact in enumerate(res.transactions)
        ]
        await dual_write_layer2(
            db=session,
            user_id=job.user_id,
            statement=target,
            transactions=extracted_rows,
            file_path=source_doc.path,
            original_filename=display_filename,
            document_type=DocumentType.BROKERAGE_STATEMENT if is_brokerage else DocumentType.BANK_STATEMENT,
            extraction_metadata={
                "is_brokerage": is_brokerage,
                "result_id": str(res.result_id),
                READING_PROVEN: reading_proven,
            },
            envelope_only=False,
            new_result_payload=res.to_payload(),
        )


def _books_itself(statement: StatementSummary) -> bool:
    """A proven reading needs no click. The statement that a person rejected is read again and waits for the person."""
    rejected = statement.stage1_status is Stage1Status.REJECTED and statement.stage1_reviewed_at is not None
    return is_high_confidence_auto_approve_candidate(statement) and not rejected


async def _persist_statement_ingestion_phase(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    job: ParseJob,
    request_id: str,
    file_type: str,
    hints: RunHints,
    source_doc: DocumentSource,
    service_instance: Any,
    slices: list[AccountExtractionSlice] | None,
    split_meta_agreed: bool | None,
    precomputed_results: list[StatementExtractionResult] | None = None,
    brokerage_router: BrokerageRouter,
    trace_emitter_factory: TraceEmitterFactory,
    clock: Clock,
    start_time: float,
    checkpoint: Callable[[str], None],
) -> StatementIngestionOutcome:
    statement_id = job.statement_id
    async with session_maker() as session:
        statement = await session.get(StatementSummary, statement_id)
        if not statement:
            logger.error(
                "Statement not found in DB after extraction",
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return StatementIngestionOutcome(
                statement_id=statement_id, status=StatementIngestionStatus.STATEMENT_NOT_FOUND
            )

        try:
            if slices is not None:
                extraction_results = list(
                    await service_instance.materialize_extracted_slices(
                        source_doc,
                        slices,
                        split_meta_agreed=split_meta_agreed,
                        institution=job.institution,
                        user_id=job.user_id,
                        file_type=file_type,
                        account_id=job.account_id,
                        db=session,
                    )
                )
            else:
                if precomputed_results is None:
                    raise ExtractionError("Non-split extraction produced no results")
                extraction_results = list(precomputed_results)
                await _materialize_non_split_results(
                    session,
                    statement=statement,
                    source_doc=source_doc,
                    job=job,
                    results=extraction_results,
                )
            extraction_result = extraction_results[0]
        except StaleRun:
            await session.rollback()
            logger.warning(
                "statement.run.heartbeat_lost_cancelled",
                run_id=str(job.run_id),
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.RUN_STALE)
        except ParseWallClockTimeoutError as exc:
            await session.rollback()
            raise RetryableStatementIngestionError(f"Statement parsing wall-clock timeout: {exc}") from exc
        except ExtractionError as exc:
            await handle_parse_failure(
                statement,
                session,
                job=job,
                message=str(exc),
                phase="extraction_started",
                progress=None,
                error_type=type(exc).__name__,
                diagnostics=_service_diagnostics(service_instance),
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED)
        except LLMError as exc:
            logger.exception(
                "Background parsing provider failure",
                statement_id=str(statement_id),
                request_id=request_id,
                phase="extraction_started",
                error_type=type(exc).__name__,
            )
            await session.rollback()
            raise RetryableStatementIngestionError(f"Statement extraction provider failure: {exc}") from exc
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.exception(
                "Deterministic extraction error; failing fast without retry",
                statement_id=str(statement_id),
                request_id=request_id,
                phase="extraction_started",
                error_type=type(exc).__name__,
            )
            await handle_parse_failure(
                statement,
                session,
                job=job,
                message=f"Internal extraction error ({type(exc).__name__}): {exc}",
                phase="extraction_started",
                progress=None,
                error_type=type(exc).__name__,
                diagnostics=_service_diagnostics(service_instance),
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED)
        except (
            SQLAlchemyError,
            OSError,
            TimeoutError,
            ConnectionError,
            DomainError,
            ValidationError,
            RuntimeError,
        ) as exc:
            logger.exception(
                "Background parsing failed unexpectedly",
                statement_id=str(statement_id),
                request_id=request_id,
                phase="extraction_started",
                error_type=type(exc).__name__,
            )
            await session.rollback()
            raise RetryableStatementIngestionError(f"Statement extraction application failure: {exc}") from exc

        try:
            await session.flush()
            await session.refresh(statement)

            occurred_at = statement.created_at or datetime.now(UTC)
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=UTC)
            caliber_results: list[StatementExtractionResult] = []
            raw_observations = list(getattr(service_instance, "last_caliber_observations", ()) or ())
            if raw_observations:
                for obs in raw_observations:
                    caliber_results.append(
                        build_caliber_observation_result(
                            source=source_doc,
                            file_type=file_type,
                            observation=obs,
                            statement=statement,
                            model=extraction_result.provenance.model,
                            provider=extraction_result.provenance.provider,
                            method=extraction_result.provenance.method,
                            is_brokerage=extraction_result.source_type.value == "brokerage_statement",
                            evidence_type=extraction_result.evidence_type,
                        )
                    )
            primary_obs, caliber_obs_map = await emit_extraction_traces(
                trace_emitter_factory(session),
                extraction_result,
                user_id=job.user_id,
                statement_id=statement.id,
                occurred_at=occurred_at,
                caliber_results=caliber_results,
            )
            for cal_res in caliber_results:
                await persist_caliber_observation_result(
                    session,
                    statement=statement,
                    result=cal_res,
                    source_trace_record_id=caliber_obs_map[cal_res.result_id].record_id,
                    run_id=job.run_id,
                )
            await persist_statement_extraction_result(
                session,
                statement=statement,
                result=extraction_result,
                source_trace_record_id=primary_obs.record_id,
                run_id=job.run_id,
            )
            prompt_fp = parsing_template_fingerprint() if file_type in PROMPT_FILE_TYPES else f"non-prompt:{file_type}"
            resolved_model_id = extraction_result.provenance.model or settings.multimodal_model
            artifact_digest = extraction_artifact_dependency_digest(
                source_hash=job.file_hash,
                preprocess_version="pdf-vision-multicaliber@1" if file_type in PROMPT_FILE_TYPES else f"{file_type}@1",
                prompt_template_fingerprint=prompt_fp,
                schema_version=SCHEMA_VERSION,
                normalizer_version="1",
                hints=hints,
            )
            statement.extraction_metadata = {
                **(statement.extraction_metadata or {}),
                "artifact_provenance": {
                    "resolved_model_id": resolved_model_id,
                    "artifact_dependency_digest": artifact_digest,
                    "prompt_template_version": PARSING_PROMPT_TEMPLATE_VERSION,
                },
            }

            candidate = _books_itself(statement)
            if is_high_confidence_auto_approve_candidate(statement):
                statement.status = BankStatementStatus.PARSED
                statement.stage1_status = Stage1Status.PENDING_REVIEW
            primary_summary: dict[str, Any] = {AUTO_APPROVE_CANDIDATE: candidate}
            caliber_verdict = getattr(service_instance, "last_caliber_verdict", None)
            if caliber_verdict is not None:
                primary_summary["caliber_reconciliation"] = caliber_verdict.to_metadata_dict()
            primary_diag = _service_diagnostics(service_instance, slice_index=0)
            if primary_diag is not None:
                primary_summary["diagnostics"] = primary_diag
            await finish_run(
                session,
                job.run_id,
                extraction_result_id=statement.current_extraction_result_id,
                result_summary=primary_summary,
            )
            checkpoint("statement_persisted")
            await brokerage_router(
                summary=statement,
                db=session,
                user_id=job.user_id,
                filename=job.filename,
                institution=job.institution,
                payload=brokerage_payload_from_extraction_result(extraction_result),
                request_id=request_id,
            )
            classify_run_id: UUID | None = None
            if statement.status is BankStatementStatus.PARSED:
                classify_run = await create_run(
                    session,
                    statement_id=statement.id,
                    user_id=job.user_id,
                    kind=RunKind.CLASSIFY,
                    actor_kind=RunActorKind.SYSTEM,
                    trigger=RunTrigger.AUTO_CLASSIFY,
                    hints=RunHints(),
                    parent_run_id=job.run_id,
                )
                classify_run_id = classify_run.id

            persisted_statements: list[StatementSummary] = [statement]
            sibling_classify_ids: list[UUID] = []
            if len(extraction_results) > 1:
                all_summaries = list(
                    (
                        await session.scalars(
                            select(StatementSummary).where(
                                StatementSummary.user_id == job.user_id,
                                StatementSummary.file_hash == job.file_hash,
                            )
                        )
                    ).all()
                )
                sibling_summaries = [s for s in all_summaries if s.id != statement.id]
                results_by_id = {str(res.result_id): res for res in extraction_results[1:]}
                for sib_idx, sibling in enumerate(sibling_summaries):
                    sib_metadata = sibling.extraction_metadata if isinstance(sibling.extraction_metadata, dict) else {}
                    raw_sib_id = sib_metadata.get("result_id")
                    sib_result_id = str(raw_sib_id) if raw_sib_id else None
                    sib_result = results_by_id.get(sib_result_id) if sib_result_id else None
                    if sib_result is None:
                        if sib_idx < len(extraction_results) - 1:
                            sib_result = extraction_results[1 + sib_idx]
                        else:
                            continue
                    sib_occurred_at = sibling.created_at or occurred_at
                    if sib_occurred_at.tzinfo is None:
                        sib_occurred_at = sib_occurred_at.replace(tzinfo=UTC)
                    sib_observation, _ = await emit_extraction_traces(
                        trace_emitter_factory(session),
                        sib_result,
                        user_id=job.user_id,
                        statement_id=sibling.id,
                        occurred_at=sib_occurred_at,
                    )
                    await persist_statement_extraction_result(
                        session,
                        statement=sibling,
                        result=sib_result,
                        source_trace_record_id=sib_observation.record_id,
                    )
                    sib_resolved_model_id = sib_result.provenance.model or settings.multimodal_model
                    sibling.extraction_metadata = {
                        **(sibling.extraction_metadata or {}),
                        "artifact_provenance": {
                            "resolved_model_id": sib_resolved_model_id,
                            "artifact_dependency_digest": artifact_digest,
                            "prompt_template_version": PARSING_PROMPT_TEMPLATE_VERSION,
                        },
                    }
                    sib_candidate = _books_itself(sibling)
                    if is_high_confidence_auto_approve_candidate(sibling):
                        sibling.status = BankStatementStatus.PARSED
                        sibling.stage1_status = Stage1Status.PENDING_REVIEW
                    sib_extract_run = await create_run(
                        session,
                        statement_id=sibling.id,
                        user_id=job.user_id,
                        kind=RunKind.EXTRACT,
                        actor_kind=RunActorKind.SYSTEM,
                        trigger=RunTrigger.UPLOAD,
                        hints=hints,
                        parent_run_id=job.run_id,
                    )
                    await claim_run(session, sib_extract_run.id)
                    sib_summary: dict[str, Any] = {AUTO_APPROVE_CANDIDATE: sib_candidate}
                    sib_diag = _service_diagnostics(service_instance, slice_index=1 + sib_idx)
                    if sib_diag is not None:
                        sib_summary["diagnostics"] = sib_diag
                    await finish_run(
                        session,
                        sib_extract_run.id,
                        extraction_result_id=sibling.current_extraction_result_id,
                        result_summary=sib_summary,
                    )
                    await brokerage_router(
                        summary=sibling,
                        db=session,
                        user_id=job.user_id,
                        filename=job.filename,
                        institution=job.institution,
                        payload=brokerage_payload_from_extraction_result(sib_result),
                        request_id=request_id,
                    )
                    persisted_statements.append(sibling)
                    if sibling.status is BankStatementStatus.PARSED:
                        sib_classify = await create_run(
                            session,
                            statement_id=sibling.id,
                            user_id=job.user_id,
                            kind=RunKind.CLASSIFY,
                            actor_kind=RunActorKind.SYSTEM,
                            trigger=RunTrigger.AUTO_CLASSIFY,
                            hints=RunHints(),
                            parent_run_id=sib_extract_run.id,
                        )
                        sibling_classify_ids.append(sib_classify.id)

            total_txns = sum(len(res.transactions) for res in extraction_results)
            await session.commit()
            logger.info(
                "statement.parse.completed",
                audit_event="statement.parse.completed",
                request_id=request_id,
                statement_id=str(statement_id),
                phase="parse_completed",
                duration_ms=round((clock() - start_time) * 1000, 2),
                transactions_count=total_txns,
                classify_run_id=str(classify_run_id) if classify_run_id is not None else None,
                split_statement_count=len(extraction_results),
            )
            record_statement_parse_outcome(
                outcome="rejected" if statement.status is BankStatementStatus.REJECTED else "success"
            )
            _record_extraction_confidence_metrics(persisted_statements)
            return StatementIngestionOutcome(
                statement_id=statement_id,
                status=StatementIngestionStatus.COMPLETED,
                transactions_count=total_txns,
                classify_run_id=classify_run_id,
                sibling_classify_run_ids=tuple(sibling_classify_ids),
            )
        except StaleRun:
            await session.rollback()
            logger.warning(
                "statement.run.finish_stale",
                run_id=str(job.run_id),
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.RUN_STALE)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.exception(
                "Deterministic statement finalization error; failing fast without retry",
                statement_id=str(statement_id),
                request_id=request_id,
                phase="statement_persisted",
                error_type=type(exc).__name__,
            )
            await handle_parse_failure(
                statement,
                session,
                job=job,
                message=f"Internal finalization error ({type(exc).__name__}): {exc}",
                phase="statement_persisted",
                progress=None,
                error_type=type(exc).__name__,
                diagnostics=_service_diagnostics(service_instance),
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED)
        except (
            SQLAlchemyError,
            OSError,
            TimeoutError,
            ConnectionError,
            DomainError,
            ValidationError,
            RuntimeError,
        ) as exc:
            logger.exception(
                "Failed to finalize statement parsing",
                statement_id=str(statement_id),
                request_id=request_id,
                phase="statement_persisted",
                error_type=type(exc).__name__,
            )
            await session.rollback()
            raise RetryableStatementIngestionError(f"Statement finalization application failure: {exc}") from exc


async def _execute_statement_ingestion(
    job: ParseJob,
    *,
    content: bytes | None,
    content_loader: ContentLoader,
    session_maker: async_sessionmaker[AsyncSession],
    extraction_service_factory: ExtractionServiceFactory,
    brokerage_router: BrokerageRouter,
    trace_emitter_factory: TraceEmitterFactory,
    clock: Clock,
) -> StatementIngestionOutcome:
    statement_id = job.statement_id
    request_id = job.request_id or str(uuid4())
    if job.request_id is None:
        job = replace(job, request_id=request_id)
    with bind_log_context(request_id=request_id, statement_id=str(statement_id), task="parse_statement"):
        file_type = job.filename.rsplit(".", 1)[-1].lower() if "." in job.filename else "pdf"
        logger.info(
            "Starting background parsing",
            filename=job.filename,
            statement_id=str(statement_id),
            request_id=request_id,
            file_type=file_type,
        )
        start_time = clock()

        early_outcome, hints = await _claim_statement_ingestion_phase(
            session_maker,
            job=job,
            request_id=request_id,
        )
        if early_outcome is not None or hints is None:
            assert early_outcome is not None
            return early_outcome

        # The claim comes first and releases the DB session before loading S3 bytes or invoking an LLM.
        if content is None:
            try:
                content = await content_loader(job.storage_key)
            except (StorageError, OSError, TimeoutError, ConnectionError, DomainError, RuntimeError, ValueError) as exc:
                raise RetryableStatementIngestionError(f"Statement content load failed: {exc}") from exc

        source_doc = DocumentSource.resolve(
            path=Path(job.storage_key),
            content=content,
            url=None,
            content_hash=job.file_hash,
            filename=job.filename,
        )
        current_phase = "parse_started"

        def checkpoint(phase: str) -> None:
            nonlocal current_phase
            current_phase = phase
            logger.info(
                "statement.parse.checkpoint",
                audit_event="statement.parse.checkpoint",
                request_id=request_id,
                statement_id=str(statement_id),
                phase=current_phase,
                file_type=file_type,
            )

        checkpoint("parse_started")
        service_instance = extraction_service_factory()
        slices: list[AccountExtractionSlice] | None = None
        split_meta_agreed: bool | None = None
        precomputed_results: list[StatementExtractionResult] | None = None

        async def _flush_diagnostics(diag: dict[str, Any]) -> None:
            try:
                async with session_maker() as diag_session:
                    await heartbeat_run(diag_session, job.run_id, result_summary={"diagnostics": diag})
                    await diag_session.commit()
            except SQLAlchemyError as diag_exc:
                logger.warning(
                    "statement.parsing.diagnostics_flush_failed",
                    run_id=str(job.run_id),
                    error_type=type(diag_exc).__name__,
                )

        try:
            async with parsing_heartbeat(job.run_id, session_maker):
                checkpoint("extraction_started")
                try:
                    if _uses_split_extraction(service_instance):
                        extract_kwargs: dict[str, Any] = {
                            "institution": job.institution,
                            "user_id": job.user_id,
                            "file_type": file_type,
                            "hints": hints,
                        }
                        if isinstance(service_instance, ExtractionService):
                            extract_kwargs["on_diagnostics"] = _flush_diagnostics
                        slices, split_meta_agreed = await service_instance.extract_document_slices(
                            source_doc,
                            **extract_kwargs,
                        )
                    else:
                        # Non-split fallback: never pass or hold an active DB session across LLM parse_documents.
                        precomputed_results = list(
                            await service_instance.parse_documents(
                                source_doc,
                                institution=job.institution,
                                user_id=job.user_id,
                                file_type=file_type,
                                account_id=job.account_id,
                                db=None,
                                hints=hints,
                            )
                        )
                except ParseWallClockTimeoutError as exc:
                    raise RetryableStatementIngestionError(f"Statement parsing wall-clock timeout: {exc}") from exc
                except ExtractionError as exc:
                    async with session_maker() as err_session:
                        err_stmt = await err_session.get(StatementSummary, statement_id)
                        if err_stmt is not None:
                            await handle_parse_failure(
                                err_stmt,
                                err_session,
                                job=job,
                                message=str(exc),
                                phase=current_phase,
                                progress=None,
                                error_type=type(exc).__name__,
                                diagnostics=_service_diagnostics(service_instance),
                            )
                    return StatementIngestionOutcome(
                        statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED
                    )
                except StaleRun:
                    raise
                except LLMError as exc:
                    logger.exception(
                        "Background parsing provider failure",
                        statement_id=str(statement_id),
                        request_id=request_id,
                        phase=current_phase,
                        error_type=type(exc).__name__,
                    )
                    raise RetryableStatementIngestionError(f"Statement extraction provider failure: {exc}") from exc
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    logger.exception(
                        "Deterministic extraction error; failing fast without retry",
                        statement_id=str(statement_id),
                        request_id=request_id,
                        phase=current_phase,
                        error_type=type(exc).__name__,
                    )
                    async with session_maker() as err_session:
                        err_stmt = await err_session.get(StatementSummary, statement_id)
                        if err_stmt is not None:
                            await handle_parse_failure(
                                err_stmt,
                                err_session,
                                job=job,
                                message=f"Internal extraction error ({type(exc).__name__}): {exc}",
                                phase=current_phase,
                                progress=None,
                                error_type=type(exc).__name__,
                                diagnostics=_service_diagnostics(service_instance),
                            )
                    return StatementIngestionOutcome(
                        statement_id=statement_id, status=StatementIngestionStatus.SOURCE_REJECTED
                    )
                except (
                    SQLAlchemyError,
                    OSError,
                    TimeoutError,
                    ConnectionError,
                    DomainError,
                    ValidationError,
                    RuntimeError,
                ) as exc:
                    logger.exception(
                        "Background parsing failed unexpectedly",
                        statement_id=str(statement_id),
                        request_id=request_id,
                        phase=current_phase,
                        error_type=type(exc).__name__,
                    )
                    raise RetryableStatementIngestionError(f"Statement extraction application failure: {exc}") from exc

                logger.info(
                    "statement.parse.extraction_completed",
                    audit_event="statement.parse.extraction_completed",
                    request_id=request_id,
                    statement_id=str(statement_id),
                    file_type=file_type,
                )
                checkpoint("extraction_completed")

                return await _persist_statement_ingestion_phase(
                    session_maker,
                    job=job,
                    request_id=request_id,
                    file_type=file_type,
                    hints=hints,
                    source_doc=source_doc,
                    service_instance=service_instance,
                    slices=slices,
                    split_meta_agreed=split_meta_agreed,
                    precomputed_results=precomputed_results,
                    brokerage_router=brokerage_router,
                    trace_emitter_factory=trace_emitter_factory,
                    clock=clock,
                    start_time=start_time,
                    checkpoint=checkpoint,
                )
        except ParseWallClockTimeoutError as exc:
            raise RetryableStatementIngestionError(f"Statement parsing wall-clock timeout: {exc}") from exc
        except StaleRun:
            logger.warning(
                "statement.run.heartbeat_lost_cancelled",
                run_id=str(job.run_id),
                statement_id=str(statement_id),
                request_id=request_id,
            )
            return StatementIngestionOutcome(statement_id=statement_id, status=StatementIngestionStatus.RUN_STALE)
