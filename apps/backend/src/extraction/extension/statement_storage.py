"""Store a reading: the file that it was read from, and the statement as its cover states it."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import BankStatementStatus, DocumentStatus, DocumentType
from src.extraction.extension.source_lifecycle import SourceIdentityCommand, resolve_source_identity
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import is_unique_violation


async def create_uploading_statement(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    account_id: UUID | None,
    file_hash: str,
    institution: str | None,
) -> StatementSummary:
    """The statement of a file that was just uploaded, before anything of it is read."""
    statement = StatementSummary(
        id=statement_id,
        user_id=user_id,
        account_id=account_id,
        file_hash=file_hash,
        institution=institution or "Pending Detection",
        status=BankStatementStatus.PARSING,
    )
    db.add(statement)
    await db.flush()
    return statement


async def store_reading(
    db: AsyncSession,
    user_id: UUID,
    statement: StatementSummary,
    *,
    file_path: Path | None = None,
    original_filename: str | None = None,
    document_type: DocumentType = DocumentType.BANK_STATEMENT,
    extraction_metadata: dict[str, Any] | None = None,
) -> StatementSummary:
    metadata = extraction_metadata if extraction_metadata is not None else statement.extraction_metadata
    statement.extraction_metadata = metadata
    document, created = await resolve_source_identity(
        db,
        SourceIdentityCommand(
            user_id=user_id,
            file_path=str(file_path) if file_path else statement.file_hash,
            file_hash=statement.file_hash,
            original_filename=original_filename or statement.file_hash,
            document_type=document_type,
        ),
    )
    if not created:
        document.original_filename = original_filename or document.original_filename
        document.document_type = document_type
    stored = await _persist_conform_statement_summary(
        db=db,
        user_id=user_id,
        file_hash=statement.file_hash,
        statement=statement,
        effective_metadata=metadata,
        uploaded_doc=document,
    )
    await db.flush()
    return stored


def _apply_conform_statement_summary_update(
    existing: StatementSummary,
    *,
    statement: StatementSummary,
    sub_key: str,
    effective_metadata: dict[str, Any] | None,
    uploaded_doc: UploadedDocument,
) -> StatementSummary:
    existing.sub_account_key = sub_key
    existing.account_id = statement.account_id if statement.account_id is not None else existing.account_id
    existing.institution = statement.institution
    existing.account_last4 = statement.account_last4
    existing.currency = statement.currency
    existing.period_start = statement.period_start
    existing.period_end = statement.period_end
    existing.opening_balance = statement.opening_balance
    existing.closing_balance = statement.closing_balance
    existing.currency_balances = statement.currency_balances
    existing.extraction_metadata = effective_metadata
    existing.confidence_score = statement.confidence_score
    existing.balance_validated = statement.balance_validated
    existing.validation_error = statement.validation_error
    existing.status = statement.status
    # parse_document builds a fresh StatementSummary and sets stage1_status there, but this
    # reused envelope is the row that gets persisted. Mirror the freshly-computed
    # pending-review marker onto it, without clobbering a state that was already reviewed
    # (approved/rejected) on a re-parse.
    if existing.stage1_status is None:
        existing.stage1_status = statement.stage1_status
    existing.uploaded_document_id = uploaded_doc.id
    return existing


async def _persist_conform_statement_summary(
    db: AsyncSession,
    *,
    user_id: UUID,
    file_hash: str,
    statement: StatementSummary,
    effective_metadata: dict[str, Any] | None,
    uploaded_doc: UploadedDocument,
) -> StatementSummary:
    """DWD conform: bind the confirmed envelope to its ODS document and persist."""
    sub_key = statement.sub_account_key or ""
    existing = (
        await db.execute(
            select(StatementSummary)
            .where(StatementSummary.user_id == user_id)
            .where(StatementSummary.file_hash == file_hash)
            .where(StatementSummary.sub_account_key == sub_key)
        )
    ).scalar_one_or_none()
    if existing is not None and existing is not statement:
        resolved = _apply_conform_statement_summary_update(
            existing,
            statement=statement,
            sub_key=sub_key,
            effective_metadata=effective_metadata,
            uploaded_doc=uploaded_doc,
        )
        db.add(resolved)
    else:
        statement.sub_account_key = sub_key
        statement.uploaded_document_id = uploaded_doc.id
        try:
            async with db.begin_nested():
                db.add(statement)
                await db.flush()
            resolved = statement
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            winner = (
                await db.execute(
                    select(StatementSummary)
                    .where(StatementSummary.user_id == user_id)
                    .where(StatementSummary.file_hash == file_hash)
                    .where(StatementSummary.sub_account_key == sub_key)
                )
            ).scalar_one_or_none()
            if winner is None:
                raise
            resolved = _apply_conform_statement_summary_update(
                winner,
                statement=statement,
                sub_key=sub_key,
                effective_metadata=effective_metadata,
                uploaded_doc=uploaded_doc,
            )
            db.add(resolved)

    # Reaching here means the parse succeeded and its facts are persisted, so the ODS document
    # advances out of 'uploaded'. Without this the status never progresses and every document
    # appears perpetually un-processed.
    uploaded_doc.status = DocumentStatus.COMPLETED
    db.add(uploaded_doc)
    return resolved
