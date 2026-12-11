"""Extraction-owned brokerage statement loading and import orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension.brokerage_import_failure import (
    BROKERAGE_IMPORTABLE_STATUSES,
    clear_brokerage_import_failure,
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


@dataclass(frozen=True, slots=True)
class PreparedStatementBrokerageImport:
    """Validated statement and brokerage import inputs prepared within a unit of work."""

    statement: StatementSummary
    statement_id: UUID
    payload: Mapping[str, Any]
    source_filename: str
    source_document_id: str
    initial_account_id: UUID | None
    request_id: str
    parsed_transactions_count: int
    has_cash_activity: bool = False


def log_brokerage_import_failure(
    exc: Exception,
    *,
    statement_id: UUID,
    request_id: str,
    audit_logger: Any,
) -> str | None:
    """Emit audit log for a failed statement brokerage import and return optional failure reason."""
    is_rejected = (
        isinstance(exc, (BrokerageImportRejectedError, PreconditionFailedError))
        or type(exc).__name__ == "PositionServiceError"
    )
    (audit_logger.warning if is_rejected else audit_logger.exception)(
        "statement.brokerage_import.failed",
        audit_event="statement.brokerage_import.failed",
        request_id=request_id,
        statement_id=str(statement_id),
        phase="brokerage_import_failed",
        error_type=type(exc).__name__,
        safe_error_message=safe_error_message(str(exc)),
    )
    if isinstance(exc, BrokerageImportRejectedError):
        return exc.message
    return str(exc) if is_rejected else None


async def execute_statement_brokerage_import(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    payload: Mapping[str, Any],
    source_filename: str,
    source_document_id: str,
    import_service: Any,
    has_cash_activity: bool = False,
) -> Any:
    """Import brokerage holdings for a statement and flush within the caller's transaction."""
    statement_id = statement.id
    try:
        import_result = await import_service.import_positions(
            db,
            user_id=user_id,
            payload=payload,
            filename=source_filename,
            source_document_id=source_document_id,
        )
    except Exception as exc:
        if type(exc).__name__ == "PositionServiceError":
            raise PreconditionFailedError(str(exc)) from exc
        raise
    if import_result.parsed_positions == 0:
        raise BrokerageImportRejectedError(
            BROKERAGE_POSITIONS_MISSING,
            "No holdings or positions were extracted from this statement. "
            "Verify the PDF contains a Holdings/Positions table, or re-run extraction with hints.",
        )
    if statement.account_id is None and import_result.account_id is not None and not has_cash_activity:
        statement.account_id = import_result.account_id
    await clear_brokerage_import_failure(db, statement_id=statement_id, user_id=user_id)
    await db.flush()
    return import_result


async def prepare_statement_brokerage_import(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
) -> PreparedStatementBrokerageImport:
    """Load and validate a statement before importing its brokerage holdings."""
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
    has_cash_activity = current_result is not None and bool(
        getattr(current_result, "balances", None) or getattr(current_result, "transactions", None)
    )
    return PreparedStatementBrokerageImport(
        statement=statement,
        statement_id=statement.id,
        payload=payload,
        source_filename=source_filename,
        source_document_id=str(statement.uploaded_document_id or statement.id),
        initial_account_id=statement.account_id,
        request_id=ensure_request_id(),
        parsed_transactions_count=len(transactions),
        has_cash_activity=has_cash_activity,
    )


async def import_statement_brokerage_positions(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    import_service: Any,
    audit_logger: Any,
) -> dict[str, Any]:
    """Prepare and import portfolio positions from a parsed brokerage statement within caller tx."""
    prepared = await prepare_statement_brokerage_import(db, statement_id=statement_id, user_id=user_id)
    audit_logger.info(
        "statement.brokerage_import.started",
        audit_event="statement.brokerage_import.started",
        request_id=prepared.request_id,
        statement_id=str(prepared.statement_id),
        phase="brokerage_import_started",
        broker=prepared.statement.institution,
        parsed_positions=prepared.parsed_transactions_count,
    )
    import_result = await execute_statement_brokerage_import(
        db,
        statement=prepared.statement,
        user_id=user_id,
        payload=prepared.payload,
        source_filename=prepared.source_filename,
        source_document_id=prepared.source_document_id,
        import_service=import_service,
        has_cash_activity=prepared.has_cash_activity,
    )
    audit_logger.info(
        "statement.brokerage_import.completed",
        audit_event="statement.brokerage_import.completed",
        request_id=prepared.request_id,
        statement_id=str(prepared.statement_id),
        phase="brokerage_import_completed",
        broker=import_result.broker,
        parsed_positions=import_result.parsed_positions,
        created_atomic_positions=import_result.created_atomic_positions,
        existing_atomic_positions=import_result.existing_atomic_positions,
        reconcile_created=import_result.reconcile_created,
        reconcile_updated=import_result.reconcile_updated,
        reconcile_disposed=import_result.reconcile_disposed,
    )
    return {**import_result.__dict__, "account_id": prepared.initial_account_id or import_result.account_id}


__all__ = [
    "PreparedStatementBrokerageImport",
    "execute_statement_brokerage_import",
    "import_statement_brokerage_positions",
    "log_brokerage_import_failure",
    "prepare_statement_brokerage_import",
]
