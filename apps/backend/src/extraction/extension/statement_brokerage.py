"""Extraction-owned brokerage statement loading and import orchestration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension.brokerage_import_failure import (
    BROKERAGE_IMPORTABLE_STATUSES,
    clear_brokerage_import_failure,
    record_brokerage_import_failure,
)
from src.extraction.extension.brokerage_positions import (
    BROKERAGE_POSITIONS_MISSING,
    BrokerageImportRejectedError,
)
from src.extraction.extension.brokerage_statement_payload import (
    brokerage_import_not_ready_reason,
    brokerage_payload_from_persisted_extraction,
    brokerage_payload_from_statement,
)
from src.extraction.extension.reviewed_statement_envelope import get_current_statement_extraction_result
from src.extraction.extension.statement_validation import resolve_statement_transactions
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.observability import ensure_request_id, safe_error_message
from src.platform import PreconditionFailedError, ResourceNotFoundError, ValidationFailedError


async def execute_statement_brokerage_import(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    payload: Mapping[str, Any],
    source_filename: str,
    source_document_id: str,
    request_id: str,
    import_service: Any,
    audit_logger: Any,
    refresh_market_data: Callable[[AsyncSession, UUID, Mapping[str, Any]], Awaitable[None]] | None = None,
    on_commit: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """Import brokerage holdings for a statement, rolling back and persisting failure metadata on error."""
    statement_id = statement.id
    try:
        import_result = await import_service.import_positions(
            db,
            user_id=user_id,
            payload=payload,
            filename=source_filename,
            source_document_id=source_document_id,
        )
        if import_result.parsed_positions == 0:
            raise BrokerageImportRejectedError(
                BROKERAGE_POSITIONS_MISSING,
                "No holdings or positions were extracted from this statement. "
                "Verify the PDF contains a Holdings/Positions table, or re-run extraction with hints.",
            )
        if statement.account_id is None and import_result.account_id is not None:
            statement.account_id = import_result.account_id
        await clear_brokerage_import_failure(db, statement_id=statement_id, user_id=user_id)
        if on_commit is not None:
            await on_commit()
    except Exception as exc:
        is_rejected = isinstance(exc, BrokerageImportRejectedError) or type(exc).__name__ == "PositionServiceError"
        (audit_logger.warning if is_rejected else audit_logger.exception)(
            "statement.brokerage_import.failed",
            audit_event="statement.brokerage_import.failed",
            request_id=request_id,
            statement_id=str(statement_id),
            phase="brokerage_import_failed",
            error_type=type(exc).__name__,
            safe_error_message=safe_error_message(str(exc)),
        )
        await db.rollback()
        try:
            await record_brokerage_import_failure(
                db,
                statement_id=statement_id,
                user_id=user_id,
                request_id=request_id,
                reason=exc.message
                if isinstance(exc, BrokerageImportRejectedError)
                else (str(exc) if is_rejected else None),
            )
            if on_commit is not None:
                await on_commit()
        except Exception as record_exc:  # noqa: BLE001
            await db.rollback()
            audit_logger.warning(
                "statement.brokerage_import.failure_not_recorded",
                request_id=request_id,
                statement_id=str(statement_id),
                error_type=type(record_exc).__name__,
            )
        if type(exc).__name__ == "PositionServiceError":
            raise PreconditionFailedError(str(exc)) from exc
        raise
    if refresh_market_data is not None:
        await refresh_market_data(db, user_id, payload)
    return import_result


async def import_statement_brokerage_positions(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    import_service: Any,
    audit_logger: Any,
    refresh_market_data: Callable[[AsyncSession, UUID, Mapping[str, Any]], Awaitable[None]] | None = None,
    on_commit: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Import portfolio positions from a parsed brokerage statement."""
    statement = (
        await db.execute(
            select(StatementSummary).where(
                StatementSummary.id == statement_id,
                StatementSummary.user_id == user_id,
                StatementSummary.status != BankStatementStatus.RETIRED,
            )
        )
    ).scalar_one_or_none()
    if statement is None:
        raise ResourceNotFoundError("Statement not found")

    transactions = await resolve_statement_transactions(db, statement)
    if statement.status not in BROKERAGE_IMPORTABLE_STATUSES:
        raise ValidationFailedError(brokerage_import_not_ready_reason(statement, len(transactions)))

    uploaded_document: UploadedDocument | None = None
    if statement.uploaded_document_id is not None:
        doc = await db.get(UploadedDocument, statement.uploaded_document_id)
        if doc is not None and doc.user_id == user_id:
            uploaded_document = doc
    if uploaded_document is None:
        uploaded_document = (
            await db.execute(
                select(UploadedDocument).where(
                    UploadedDocument.user_id == user_id,
                    UploadedDocument.file_hash == statement.file_hash,
                )
            )
        ).scalar_one_or_none()

    source_filename = uploaded_document.original_filename if uploaded_document else statement.file_hash
    current_result = (
        await get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement.id, statement=statement
        )
        if statement.current_extraction_result_id is not None
        else None
    )
    payload = brokerage_payload_from_persisted_extraction(
        statement=statement,
        uploaded_document=uploaded_document,
        extraction_result=current_result,
    ) or brokerage_payload_from_statement(statement, transactions)
    request_id = ensure_request_id()
    captured_statement_id = statement.id
    initial_account_id = statement.account_id
    source_document_id = str(statement.uploaded_document_id or captured_statement_id)
    audit_logger.info(
        "statement.brokerage_import.started",
        audit_event="statement.brokerage_import.started",
        request_id=request_id,
        statement_id=str(captured_statement_id),
        phase="brokerage_import_started",
        broker=statement.institution,
        parsed_positions=len(transactions),
    )
    import_result = await execute_statement_brokerage_import(
        db,
        statement=statement,
        user_id=user_id,
        payload=payload,
        source_filename=source_filename,
        source_document_id=source_document_id,
        request_id=request_id,
        import_service=import_service,
        audit_logger=audit_logger,
        refresh_market_data=refresh_market_data,
        on_commit=on_commit,
    )
    audit_logger.info(
        "statement.brokerage_import.completed",
        audit_event="statement.brokerage_import.completed",
        request_id=request_id,
        statement_id=str(captured_statement_id),
        phase="brokerage_import_completed",
        broker=import_result.broker,
        parsed_positions=import_result.parsed_positions,
        created_atomic_positions=import_result.created_atomic_positions,
        existing_atomic_positions=import_result.existing_atomic_positions,
        reconcile_created=import_result.reconcile_created,
        reconcile_updated=import_result.reconcile_updated,
        reconcile_disposed=import_result.reconcile_disposed,
    )
    return {**import_result.__dict__, "account_id": initial_account_id or import_result.account_id}


__all__ = [
    "execute_statement_brokerage_import",
    "import_statement_brokerage_positions",
]
