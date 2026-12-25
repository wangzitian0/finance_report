"""Statement upload, listing, retrieval, and retirement routes."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
from datetime import date
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError

import src.routers.statements as _pkg
from src.database import get_session_maker
from src.deps import Ctx, CurrentUserId, Pagination, ReadCtx
from src.extraction import (
    DEFAULT_STALE_AFTER_DAYS,
    ParseJob,
    RetireStatementCommand,
    RunActorKind,
    RunHints,
    RunKind,
    RunTrigger,
)
from src.platform import (
    BadGatewayError,
    ConflictError,
    DomainError,
    InternalServiceError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    ValidationFailedError,
    is_unique_violation,
)
from src.runtime import StorageError
from src.schemas import AccountCoverageListResponse, BankStatementListResponse, BankStatementResponse
from src.schemas.extraction import StatementAccountRequest

router = APIRouter()


@router.post("", response_model=BankStatementResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_statement(
    file: UploadFile = File(...),
    institution: Annotated[str | None, Form()] = None,
    account_id: Annotated[UUID | None, Form()] = None,
    *,
    user_id: CurrentUserId,
) -> BankStatementResponse:
    """Upload a financial statement and enqueue parsing."""
    filename = Path(file.filename or "unknown").name or "unknown"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else "pdf"
    if extension not in _pkg._ALLOWED_EXTENSIONS:
        raise ValidationFailedError(f"Unsupported file type: {extension}")

    institution = institution.strip() if institution else None
    if extension == "csv" and not institution:
        raise ValidationFailedError("Institution is required for CSV uploads. Please select an institution and retry.")

    content = await _pkg._read_bounded_upload(file, max_bytes=_pkg.MAX_UPLOAD_BYTES)
    file_hash = hashlib.sha256(content).hexdigest()

    maker = get_session_maker()
    # Close Session 1 before S3 upload so no pooled DBAPI connection stays checked out across storage I/O.
    async with maker() as db:
        if account_id is not None:
            await _pkg.account_service.ensure_owned_account(db, user_id, account_id)

        if await _pkg.has_duplicate_statement_hash(db, user_id, file_hash):
            raise ConflictError("Duplicate statement upload")

        await db.rollback()

    statement_id = uuid4()
    request_id = _pkg.ensure_request_id()
    file_hash_prefix = file_hash[:12]
    _pkg.logger.info(
        "statement.upload.accepted",
        audit_event="statement.upload.accepted",
        request_id=request_id,
        user_id=str(user_id),
        statement_id=str(statement_id),
        filename=filename,
        file_type=extension,
        institution=institution or "(auto-detect)",
        file_size_bytes=len(content),
        file_hash_prefix=file_hash_prefix,
        has_account_id=account_id is not None,
    )
    storage_key = _pkg.build_statement_storage_key(statement_id=statement_id, file_hash=file_hash, extension=extension)
    storage = _pkg.StorageService()
    try:
        await _pkg.run_in_threadpool(
            storage.upload_bytes,
            key=storage_key,
            content=content,
            content_type=mimetypes.guess_type(filename)[0] or "application/pdf",
        )
    except StorageError as exc:
        _pkg.logger.error(
            "statement.upload.storage_failed",
            audit_event="statement.upload.storage_failed",
            request_id=request_id,
            statement_id=str(statement_id),
            phase="storage_upload_failed",
            progress=None,
            filename=filename,
            file_type=extension,
            file_size_bytes=len(content),
            file_hash_prefix=file_hash_prefix,
            error_type=type(exc).__name__,
            safe_error_message=_pkg.safe_error_message(str(exc)),
        )
        raise ServiceUnavailableError(str(exc)) from exc

    _pkg.logger.info(
        "statement.upload.storage_saved",
        audit_event="statement.upload.storage_saved",
        request_id=request_id,
        statement_id=str(statement_id),
        storage_key=storage_key,
        file_hash_prefix=file_hash_prefix,
    )

    persist_exc: Exception | None = None
    async with maker() as db:
        try:
            if not await _pkg.release_file_of_removed_statements(db, user_id, file_hash):
                raise ConflictError("Duplicate statement upload")
            statement = await _pkg.create_uploading_statement(
                db,
                statement_id=statement_id,
                user_id=user_id,
                account_id=account_id,
                file_hash=file_hash,
                institution=institution,
            )
            await _pkg.register_statement_source(
                db, statement=statement, storage_key=storage_key, original_filename=filename
            )
            run = await _pkg.create_run(
                db,
                statement_id=statement_id,
                user_id=user_id,
                kind=RunKind.EXTRACT,
                actor_kind=RunActorKind.USER,
                trigger=RunTrigger.UPLOAD,
                hints=RunHints(),
            )
            run_id = run.id
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - mapped and re-raised after closing session and deleting S3 key
            await db.rollback()
            persist_exc = exc
        else:
            response = await _pkg._compose_statement_response_by_id(db, statement_id, user_id)
            await db.commit()

    if persist_exc is not None:
        try:
            await _pkg.run_in_threadpool(storage.delete_object, storage_key)
        except StorageError as store_exc:
            _pkg.logger.error(
                "Failed to clean up storage object after DB error",
                error=str(store_exc),
                error_id=_pkg.ErrorIds.STORAGE_DELETE_FAILED,
            )
        if isinstance(persist_exc, IntegrityError) and is_unique_violation(persist_exc):
            raise ConflictError("Duplicate statement upload") from persist_exc
        if isinstance(persist_exc, DomainError):
            raise persist_exc
        raise InternalServiceError("Failed to persist statement metadata") from persist_exc

    await _pkg._enqueue_parse_job(
        db,
        job=ParseJob(
            statement_id=statement_id,
            run_id=run_id,
            filename=filename,
            institution=institution,
            user_id=user_id,
            account_id=account_id,
            file_hash=file_hash,
            storage_key=storage_key,
            request_id=request_id,
        ),
        content=content,
        file_type=extension,
    )
    return response


@router.get("", response_model=BankStatementListResponse)
async def list_statements(*, ctx: ReadCtx, pagination: Pagination) -> BankStatementListResponse:
    """List non-retired statements for the current user."""
    return await _pkg._list_statements_page_response(
        ctx.db,
        ctx.user_id,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/coverage", response_model=AccountCoverageListResponse)
async def list_statement_coverage(
    ctx: ReadCtx,
    as_of: date | None = Query(None, description="Date used for stale-account evaluation"),
    stale_after_days: int = Query(
        DEFAULT_STALE_AFTER_DAYS,
        ge=1,
        le=366,
        description="Number of days after latest confirmed source date before an account is stale",
    ),
) -> AccountCoverageListResponse:
    """List statement coverage status for active accounts."""
    return await _pkg.get_account_statement_coverage(
        ctx.db,
        ctx.user_id,
        as_of=as_of,
        stale_after_days=stale_after_days,
        one_history=await _pkg.statements_of_one_history(ctx.db, ctx.user_id),
    )


@router.get("/{statement_id}", response_model=BankStatementResponse)
async def get_statement(statement_id: UUID, ctx: ReadCtx) -> BankStatementResponse:
    """Get a statement with all its transactions."""
    response = await _pkg._compose_statement_response(
        ctx.db, await _pkg._get_statement_or_404(ctx.db, statement_id, ctx.user_id), ctx.user_id
    )
    kind = (await _pkg.active_run_kinds(ctx.db, [statement_id])).get(statement_id)
    response.active_run_kind = kind.value if kind is not None else None
    return response


@router.patch("/{statement_id}", response_model=BankStatementResponse)
async def update_statement(statement_id: UUID, request: StatementAccountRequest, ctx: Ctx) -> BankStatementResponse:
    """Say which account a file is of. The books follow; a file that waited for this goes in.

    An active run gives 409. The account is an own asset or liability account in the currency of the file.
    """
    await _pkg._get_statement_or_404(ctx.db, statement_id, ctx.user_id)
    await _pkg.set_statement_account(
        ctx.db,
        statement_id,
        ctx.user_id,
        request.account_id,
        dependencies=_pkg.compose_statement_posting_dependencies(),
    )
    await ctx.db.commit()
    return await _pkg._compose_statement_response_by_id(ctx.db, statement_id, ctx.user_id)


@router.get(
    "/{statement_id}/document",
    responses={
        200: {
            "description": "Original uploaded statement document bytes.",
            "content": {"application/pdf": {}, "text/csv": {}, "image/png": {}, "image/jpeg": {}},
        }
    },
)
async def get_statement_document(statement_id: UUID, user_id: CurrentUserId) -> Response:
    """Stream the original uploaded document for a statement, same-origin."""
    maker = get_session_maker()
    async with maker() as db:
        statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
        uploaded_document = await _pkg._resolve_uploaded_document(db, statement, user_id)
        if uploaded_document is None:
            raise ResourceNotFoundError("No uploaded document is associated with this statement")
        file_path = uploaded_document.file_path
        original_filename = uploaded_document.original_filename
        await db.rollback()
    try:
        content = await asyncio.to_thread(_pkg.StorageService().get_object, file_path)
    except StorageError as exc:
        _pkg.logger.warning("Could not fetch statement document", error=str(exc), statement_id=str(statement_id))
        raise BadGatewayError("Statement document is temporarily unavailable") from exc
    media_type = mimetypes.guess_type(original_filename)[0] or "application/pdf"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/{statement_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_statement(statement_id: UUID, ctx: Ctx) -> None:
    """Retire a statement from product views while retaining source history."""
    await _pkg.retire_statement(
        ctx.db,
        RetireStatementCommand(statement_id=statement_id, user_id=ctx.user_id),
        base_currency=await ctx.get_base_currency(),
        dependencies=_pkg.compose_statement_posting_dependencies(),
    )
    await ctx.db.flush()
