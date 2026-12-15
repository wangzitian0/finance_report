"""Statement run orchestration and status routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, status
from sqlalchemy.ext.asyncio import AsyncSession

import src.routers.statements as _pkg
from src.deps import Ctx, Pagination, ReadCtx
from src.extraction import BankStatementStatus, ParseJob, RunHints, StatementRunRecord, StatementSummaryView
from src.platform import ServiceUnavailableError, ValidationFailedError
from src.runtime import StorageError
from src.schemas import StatementRunListResponse, StatementRunRequest

router = APIRouter()


async def _get_run_record(db: AsyncSession, statement_id: UUID, user_id: UUID, run_id: UUID) -> StatementRunRecord:
    return next(run for run in await _pkg.list_runs(db, statement_id, user_id) if run.id == run_id)


async def _enqueue_parse_job(
    db: AsyncSession,
    *,
    job: ParseJob,
    content: bytes,
    file_type: str,
) -> None:
    task = await _pkg.submit_parse_pipeline(job=job, content=content, db=db)
    if task is not None:
        _pkg._track_task(task)
    _pkg.logger.info(
        "statement.parse.enqueued",
        audit_event="statement.parse.enqueued",
        request_id=job.request_id,
        statement_id=str(job.statement_id),
        filename=job.filename,
        file_type=file_type,
    )


async def _queue_statement_reparse(
    db: AsyncSession,
    statement: StatementSummaryView,
    user_id: UUID,
    *,
    allowed_statuses: frozenset[BankStatementStatus],
    hints: RunHints | None = None,
    strict_hints: bool = False,
    while_pending: Callable[[], Awaitable[Any]] | None = None,
    build_response: Callable[[UUID], Awaitable[Any]] | None = None,
) -> Any:
    """Start a user rerun of the statement, commit it, dispatch its job and return its run id or built response.

    `start_user_extract_run` owns the order of the steps and the rules: the CSV rule, the storage read, the row
    lock, the status check, the run insert. This function maps its errors to HTTP and dispatches the job.
    The reject passes `while_pending`, so its writes and the run commit together.
    """
    uploaded_document = await _pkg._resolve_uploaded_document(db, statement, user_id)
    if uploaded_document is None:
        raise StorageError("Source document is no longer available for reparse")
    storage_key = uploaded_document.file_path
    filename = uploaded_document.original_filename
    file_type = filename.rsplit(".", 1)[-1].lower() if "." in filename else "pdf"
    request_id = _pkg.ensure_request_id()
    # The rerun gives the institution as a hint only when the current source result states it. An institution
    # that only the reviewer stated is no source fact: the rerun reads the source again without it (#3167).
    source_result = await _pkg.get_current_statement_extraction_result(
        db, user_id=user_id, statement_id=statement.id, statement=statement
    )
    if source_result is not None:
        institution_hint = source_result.institution
    else:
        institution_hint = None if statement.institution == "Pending Detection" else statement.institution
    # End the read-only transaction, so no database transaction stays open during the storage read (#3156).
    await db.commit()
    started = await _pkg.start_user_extract_run(
        db,
        statement_id=statement.id,
        user_id=user_id,
        file_type=file_type,
        hints=hints or RunHints(),
        allowed_statuses=allowed_statuses,
        strict_hints=strict_hints,
        load_content=lambda: _pkg.run_in_threadpool(_pkg.StorageService().get_object, storage_key),
        while_pending=while_pending,
    )
    stmt = started.statement
    stmt_id, account_id, file_hash = stmt.id, stmt.account_id, stmt.file_hash
    run_id = started.run_id
    await db.commit()
    payload = await build_response(run_id) if build_response is not None else run_id
    if build_response is not None:
        await db.commit()
    await _pkg._enqueue_parse_job(
        db,
        job=ParseJob(
            statement_id=stmt_id,
            run_id=run_id,
            filename=filename,
            institution=institution_hint,
            user_id=user_id,
            account_id=account_id,
            file_hash=file_hash,
            storage_key=storage_key,
            request_id=request_id,
            force_prefect=True,
        ),
        content=started.content,
        file_type=file_type,
    )
    return payload


async def _queue_classify_run(
    db: AsyncSession, statement_id: UUID, user_id: UUID, hints: RunHints
) -> StatementRunRecord:
    """Start a user classify run, commit it, then run it as a task of this process."""
    run_id = await _pkg.start_user_classify_run(db, statement_id=statement_id, user_id=user_id, hints=hints)
    await db.commit()
    record = await _get_run_record(db, statement_id, user_id, run_id)
    await db.commit()
    try:
        task = await _pkg.submit_classify_run(run_id, db=db)
        if task is not None:
            _pkg._track_task(task)
    except Exception as exc:  # noqa: BLE001 - a run that no task owns would stay requested until the reaper
        await _pkg.fail_run(db, run_id, error_code="dispatch_failed", error_message="The run could not start.")
        await db.commit()
        raise ServiceUnavailableError("The classification could not start. Try again.") from exc
    return record


@router.post("/{statement_id}/runs", response_model=StatementRunRecord, status_code=status.HTTP_202_ACCEPTED)
async def create_statement_run(
    statement_id: UUID,
    request: StatementRunRequest,
    *,
    ctx: Ctx,
) -> StatementRunRecord:
    """Run the extraction or the classification of a statement again, with optional hints.

    The actor of the run is the authenticated user. An active run gives 409 with `active_run_id`. A classify run
    needs a parsed statement, takes the hints for every file type, and runs as a task of this process.
    """
    db, user_id = ctx.db, ctx.user_id
    statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
    if request.kind == "classify":
        if statement.status is not BankStatementStatus.PARSED:
            raise ValidationFailedError("Can only classify again for a parsed statement")
        return await _pkg._queue_classify_run(db, statement_id, user_id, request.hints)
    if statement.status not in _pkg._RERUN_STATUSES:
        raise ValidationFailedError("Can only run again for parsed, rejected, or stuck parsing statements")
    try:
        return await _pkg._queue_statement_reparse(
            db,
            statement,
            user_id,
            hints=request.hints,
            allowed_statuses=_pkg._RERUN_STATUSES,
            strict_hints=True,
            build_response=lambda rid: _get_run_record(db, statement_id, user_id, rid),
        )
    except StorageError as exc:
        raise ServiceUnavailableError(f"Failed to fetch file from storage: {exc}") from exc


@router.get("/{statement_id}/runs", response_model=StatementRunListResponse)
async def list_statement_runs(statement_id: UUID, *, ctx: ReadCtx, pagination: Pagination) -> StatementRunListResponse:
    """List the runs of a statement by attempt number, with their hints, actor, state and error."""
    await _pkg._get_statement_or_404(ctx.db, statement_id, ctx.user_id)
    runs, total = await _pkg.list_runs_page(
        ctx.db,
        statement_id,
        ctx.user_id,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return StatementRunListResponse(items=runs, total=total)
