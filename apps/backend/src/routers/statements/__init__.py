"""Statement extraction API router package."""

from __future__ import annotations

from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from src.composition import (
    compose_correction_callbacks,
    compose_statement_posting_dependencies,
    keep_correction,
    submit_classify_run,
    submit_parse_pipeline,
)
from src.extraction import (
    AtomicTransactionView,
    BankStatementStatus,
    EvidenceTraversalStep,
    RelationalLineageNode,
    StatementSummaryView,
    acquire_user_statement_approval_lock,
    active_run_kinds,
    approve_statement_workflow,
    assign_statement_account,
    confirm_reviewed_statement_envelope,
    conflict_resolution_is_current,
    create_run,
    create_statement_account_from_confirmation,
    create_uploading_statement,
    current_reviewed_statement_envelope,
    custody_account_type_of,
    fail_run,
    find_other_account_statement_matches,
    get_account_statement_coverage,
    statements_of_one_history,
    get_active_statement_by_id,
    get_current_statement_extraction_result,
    has_duplicate_statement_hash,
    is_source_result_promoted_authoritative,
    list_runs,
    list_runs_page,
    list_statement_caliber_results,
    list_statements_page,
    load_evidence_lineage,
    other_account_matches_not_confirmed,
    posting_count_or_conflict as _posting_count_or_conflict,
    register_statement_source,
    reject_statement_workflow,
    resolve_statement_conflicts,
    resolve_statement_posting_account,
    resolve_statement_transactions,
    resolve_uploaded_document as _resolve_uploaded_document,
    release_file_of_removed_statements,
    retire_statement,
    start_user_classify_run,
    start_user_extract_run,
    supports_reviewed_statement_envelope,
    track_parse_task as _track_task,
    validate_balance_chain,
)
from src.ledger import account_service, rows_to_confirm
from src.observability import ErrorIds, ensure_request_id, get_logger, safe_error_message
from src.platform import ContentTooLargeError, ResourceNotFoundError
from src.reconciliation import (
    CorrectionLoopService,
    auto_fill_default_statement_dispositions,
    classification_suggestions,
    list_pending_classification_suggestions_page,
    record_classification_feedback,
    record_correction,
)
from src.runtime import StorageService
from src.schemas import BankStatementListResponse, BankStatementResponse
from src.schemas.evidence import (
    EvidenceLineageEdge,
    EvidenceLineageNode,
    EvidenceNodeProperties,
    build_edge_properties,
    build_node_properties,
)
from src.schemas.extraction import (
    CorrectionRequest,
    compose_statement_list_item_response,
    compose_statement_response,
)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 64 * 1024
_ALLOWED_EXTENSIONS = {"pdf", "csv", "png", "jpg", "jpeg"}
# A user can run the extraction again from these statuses.
_RERUN_STATUSES = frozenset({BankStatementStatus.PARSED, BankStatementStatus.REJECTED, BankStatementStatus.PARSING})
# A reject can start from these statuses. A retired or uploaded statement has no parse to run again.
_REJECT_STATUSES = _RERUN_STATUSES | {BankStatementStatus.APPROVED}
logger = get_logger(__name__)

_CORRECTION_LOOP = CorrectionLoopService()


def _node_dto(node: RelationalLineageNode) -> EvidenceLineageNode:
    return EvidenceLineageNode(
        id=node.id,
        node_kind=node.node_kind,
        entity_type=node.entity_type,
        entity_id=node.entity_id,
        properties=cast(EvidenceNodeProperties, build_node_properties(node.node_kind, node.properties)),
    )


def _edge_dto(step: EvidenceTraversalStep, *, direction: str) -> EvidenceLineageEdge:
    e = step.edge
    return EvidenceLineageEdge(
        id=e.id,
        from_node_id=e.from_node_id,
        to_node_id=e.to_node_id,
        relation=e.relation,
        direction=cast(Literal["upstream", "downstream"], direction),
        depth=step.depth,
        properties=build_edge_properties(e.properties),
    )


def _txn_direction(txn: AtomicTransactionView) -> Literal["IN", "OUT"] | None:
    val = txn.direction.value if hasattr(txn.direction, "value") else txn.direction
    if val == "IN":
        return "IN"
    if val == "OUT":
        return "OUT"
    return None


async def _compose_statement_response(
    db: AsyncSession, statement: StatementSummaryView, user_id: UUID
) -> BankStatementResponse:
    uploaded_document = await _resolve_uploaded_document(db, statement, user_id)
    transactions = await resolve_statement_transactions(db, statement)
    row_ids = [t.id for t in transactions]
    return compose_statement_response(
        statement,
        uploaded_document,
        transactions,
        suggestions=await classification_suggestions(db, row_ids),
        to_confirm=await _to_confirm(db, user_id, row_ids),
    )


async def _to_confirm(db: AsyncSession, user_id: UUID, row_ids: list[UUID]) -> set[UUID]:
    """The rows of these that are in the books with a category that nobody is sure of."""
    return {row.row_id for row in await rows_to_confirm(db, user_id, row_ids=row_ids)} if row_ids else set()


async def _get_statement_or_404(db: AsyncSession, statement_id: UUID, user_id: UUID) -> StatementSummaryView:
    stmt = await get_active_statement_by_id(db, statement_id, user_id)
    if stmt is None:
        raise ResourceNotFoundError("Statement not found")
    return stmt


async def _compose_statement_response_by_id(
    db: AsyncSession, statement_id: UUID, user_id: UUID
) -> BankStatementResponse:
    return await _compose_statement_response(db, await _get_statement_or_404(db, statement_id, user_id), user_id)


async def _list_statements_page_response(
    db: AsyncSession,
    user_id: UUID,
    *,
    pending_review_only: bool,
    limit: int,
    offset: int,
) -> BankStatementListResponse:
    statements, documents, total = await list_statements_page(
        db,
        user_id,
        pending_review_only=pending_review_only,
        limit=limit,
        offset=offset,
    )
    run_kinds = await active_run_kinds(db, [s.id for s in statements])
    items = [compose_statement_list_item_response(s, documents[s.id]) for s in statements]
    for item in items:
        kind = run_kinds.get(item.id)
        item.active_run_kind = kind.value if kind is not None else None
    return BankStatementListResponse(items=items, total=total)


def build_statement_storage_key(*, statement_id: UUID, file_hash: str, extension: str) -> str:
    safe_extension = extension.lower() if extension.lower() in _ALLOWED_EXTENSIONS else "bin"
    return f"statements/{statement_id}/{file_hash[:16]}.{safe_extension}"


async def _read_bounded_upload(file: UploadFile, *, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    """Read an upload in bounded chunks and fail with 413 as soon as max_bytes is exceeded (#2956)."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes + 1 - total
        chunk = await file.read(min(_UPLOAD_CHUNK_BYTES, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ContentTooLargeError("File exceeds 10MB limit")
        chunks.append(chunk)
    return b"".join(chunks)


from src.routers.statements import classifications, ingestion, lineage, review, runs  # noqa: E402
from src.routers.statements.classifications import (  # noqa: E402
    create_classification_feedback,
    create_correction,
    get_correction_loop_replay,
    list_classification_suggestions,
)
from src.routers.statements.ingestion import (  # noqa: E402
    delete_statement,
    get_statement,
    get_statement_document,
    list_pending_review,
    list_statement_coverage,
    list_statements,
    upload_statement,
)
from src.routers.statements.lineage import get_evidence_lineage  # noqa: E402
from src.routers.statements.review import (  # noqa: E402
    _approval_response,
    _build_caliber_review_payload,
    _envelope_response,
    _parse_iso_date_or_none,
    approve_statement_stage1,
    confirm_statement_review_envelope,
    get_review_conflicts,
    get_statement_for_review,
    reject_statement_stage1,
    resolve_review_conflicts,
)
from src.routers.statements.runs import (  # noqa: E402
    _enqueue_parse_job,
    _get_run_record,
    _queue_classify_run,
    _queue_statement_reparse,
    create_statement_run,
    list_statement_runs,
)

# Register static paths before parameterized /{statement_id} routes.
router = APIRouter(tags=["statements"])
router.include_router(classifications.router, prefix="/statements")
router.include_router(lineage.router, prefix="/statements")
router.include_router(ingestion.router, prefix="/statements")
router.include_router(runs.router, prefix="/statements")
router.include_router(review.router, prefix="/statements")

__all__ = [
    "CorrectionRequest",
    "MAX_UPLOAD_BYTES",
    "_ALLOWED_EXTENSIONS",
    "_CORRECTION_LOOP",
    "_REJECT_STATUSES",
    "_RERUN_STATUSES",
    "_UPLOAD_CHUNK_BYTES",
    "_approval_response",
    "_build_caliber_review_payload",
    "_compose_statement_response",
    "_compose_statement_response_by_id",
    "_edge_dto",
    "_enqueue_parse_job",
    "_envelope_response",
    "_get_run_record",
    "_get_statement_or_404",
    "_list_statements_page_response",
    "_node_dto",
    "_parse_iso_date_or_none",
    "_posting_count_or_conflict",
    "_queue_classify_run",
    "_queue_statement_reparse",
    "_read_bounded_upload",
    "_resolve_uploaded_document",
    "_track_task",
    "_txn_direction",
    "account_service",
    "acquire_user_statement_approval_lock",
    "active_run_kinds",
    "approve_statement_stage1",
    "approve_statement_workflow",
    "assign_statement_account",
    "auto_fill_default_statement_dispositions",
    "build_statement_storage_key",
    "classification_suggestions",
    "classifications",
    "compose_correction_callbacks",
    "compose_statement_posting_dependencies",
    "keep_correction",
    "confirm_reviewed_statement_envelope",
    "conflict_resolution_is_current",
    "confirm_statement_review_envelope",
    "create_classification_feedback",
    "create_correction",
    "create_run",
    "create_statement_account_from_confirmation",
    "create_statement_run",
    "create_uploading_statement",
    "current_reviewed_statement_envelope",
    "custody_account_type_of",
    "delete_statement",
    "ensure_request_id",
    "fail_run",
    "find_other_account_statement_matches",
    "get_account_statement_coverage",
    "statements_of_one_history",
    "get_active_statement_by_id",
    "get_correction_loop_replay",
    "get_current_statement_extraction_result",
    "get_evidence_lineage",
    "get_review_conflicts",
    "get_statement",
    "get_statement_document",
    "get_statement_for_review",
    "has_duplicate_statement_hash",
    "ingestion",
    "is_source_result_promoted_authoritative",
    "lineage",
    "list_classification_suggestions",
    "list_pending_classification_suggestions_page",
    "list_pending_review",
    "list_runs",
    "list_runs_page",
    "list_statement_caliber_results",
    "list_statement_coverage",
    "list_statement_runs",
    "list_statements",
    "list_statements_page",
    "load_evidence_lineage",
    "logger",
    "other_account_matches_not_confirmed",
    "record_classification_feedback",
    "record_correction",
    "register_statement_source",
    "reject_statement_stage1",
    "reject_statement_workflow",
    "resolve_review_conflicts",
    "resolve_statement_conflicts",
    "resolve_statement_posting_account",
    "resolve_statement_transactions",
    "release_file_of_removed_statements",
    "retire_statement",
    "review",
    "router",
    "run_in_threadpool",
    "runs",
    "safe_error_message",
    "start_user_classify_run",
    "start_user_extract_run",
    "submit_classify_run",
    "submit_parse_pipeline",
    "supports_reviewed_statement_envelope",
    "upload_statement",
    "validate_balance_chain",
    "ErrorIds",
    "StorageService",
]
