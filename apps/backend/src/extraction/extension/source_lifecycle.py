"""Extraction-owned source identity and ordinary lifecycle commands."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import BankStatementStatus, DocumentStatus, DocumentType
from src.extraction.base.types import RetireStatementCommand
from src.extraction.extension.statement_runs import active_run_kinds
from src.extraction.extension.transaction_identity import REMOVED_FILE_HASH
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import ResourceNotFoundError, is_unique_violation

if TYPE_CHECKING:
    from src.extraction.extension.statement_posting import StatementPostingDependencies


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceIdentityCommand:
    """Typed values needed to resolve one immutable uploaded source."""

    user_id: UUID
    file_path: str
    file_hash: str
    original_filename: str
    document_type: DocumentType
    extraction_metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, UUID):
            raise TypeError("user_id must be a UUID")
        if not isinstance(self.document_type, DocumentType):
            raise TypeError("document_type must be a DocumentType")
        for name in ("file_path", "file_hash", "original_filename"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} is required")


async def resolve_source_identity(
    db: AsyncSession,
    command: SourceIdentityCommand,
) -> tuple[UploadedDocument, bool]:
    """Insert a source under a savepoint or return the concurrent winner."""
    candidate = UploadedDocument(
        user_id=command.user_id,
        file_path=command.file_path,
        file_hash=command.file_hash,
        original_filename=command.original_filename,
        document_type=command.document_type,
        extraction_metadata=command.extraction_metadata,
    )
    try:
        async with db.begin_nested():
            db.add(candidate)
            await db.flush()
        return candidate, True
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        winner = (
            await db.execute(
                select(UploadedDocument).where(
                    UploadedDocument.user_id == command.user_id,
                    UploadedDocument.file_hash == command.file_hash,
                )
            )
        ).scalar_one_or_none()
        if winner is None:
            raise RuntimeError("source identity conflict did not expose a canonical winner") from None
        return winner, False


async def release_file_of_removed_statements(db: AsyncSession, user_id: UUID, file_hash: str) -> bool:
    """Let a file be uploaded again after every statement of it was removed. ``False``: one of them still stands.

    The removed statements and their document keep what they were read from, and give up the name that a second upload
    of the same bytes needs. A statement that is still being read keeps it.
    """
    statements = list(
        await db.scalars(
            select(StatementSummary)
            .where(StatementSummary.user_id == user_id, StatementSummary.file_hash == file_hash)
            .with_for_update()
        )
    )
    if any(statement.status is not BankStatementStatus.RETIRED for statement in statements):
        return False
    if await active_run_kinds(db, [statement.id for statement in statements]):
        return False
    documents = list(
        await db.scalars(
            select(UploadedDocument)
            .where(UploadedDocument.user_id == user_id, UploadedDocument.file_hash == file_hash)
            .with_for_update()
        )
    )
    if not statements:
        return True
    released = hashlib.sha256(f"{file_hash}:{statements[0].id}".encode()).hexdigest()
    for document in documents:
        document.extraction_metadata = {**(document.extraction_metadata or {}), REMOVED_FILE_HASH: file_hash}
        document.file_hash = released
    for statement in statements:
        statement.file_hash = released
    await db.flush()
    return True


async def retire_statement(
    db: AsyncSession,
    command: RetireStatementCommand,
    *,
    base_currency: str | None = None,
    dependencies: StatementPostingDependencies | None = None,
) -> StatementSummary:
    """Retire product visibility while retaining source content and lineage."""
    statement = (
        await db.execute(
            select(StatementSummary)
            .where(
                StatementSummary.id == command.statement_id,
                StatementSummary.user_id == command.user_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if statement is None:
        raise ResourceNotFoundError("Statement not found or access denied")

    was_approved = statement.status == BankStatementStatus.APPROVED
    statement.status = BankStatementStatus.RETIRED
    if statement.uploaded_document_id is not None:
        document = await db.get(UploadedDocument, statement.uploaded_document_id)
        if document is not None and document.user_id == command.user_id:
            document.status = DocumentStatus.RETIRED
    await db.flush()
    from src.extraction.extension.statement_posting import (
        reconcile_statement_custody_chains,
        release_statement_ledger_effects,
        settle_transfers_after_change,
    )

    # A retire releases the rows that only this statement owns, whatever its earlier status (#2888).
    # A statement that was not approved retires even when its rows cannot be resolved. An approved one fails closed.
    await release_statement_ledger_effects(
        db,
        statement,
        command.user_id,
        was_approved=was_approved,
        reason="Statement retired",
        base_currency=base_currency,
        dependencies=dependencies,
        tolerate_unresolved_rows=not was_approved,
    )
    if was_approved:
        await reconcile_statement_custody_chains(
            db,
            statement=statement,
            user_id=command.user_id,
            base_currency=base_currency,
            dependencies=dependencies,
        )
    await settle_transfers_after_change(db, command.user_id, dependencies=dependencies, base_currency=base_currency)
    await db.flush()
    return statement


__all__ = [
    "RetireStatementCommand",
    "SourceIdentityCommand",
    "release_file_of_removed_statements",
    "resolve_source_identity",
    "retire_statement",
]
