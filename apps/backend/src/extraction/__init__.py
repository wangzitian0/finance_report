"""``extraction`` — statement-parsing and evidence-lineage bounded context."""

from __future__ import annotations

from src.extraction.base import validation
from src.extraction.base.decoding import JSON_MAX_TOKENS
from src.extraction.extension._coerce import scan_balanced_json_candidates
from src.extraction.extension.prompts.hints import hints_block
from src.extraction.base.caliber_reconciler import (
    CaliberObservation,
    CaliberReconciliationVerdict,
    DiscrepancyTarget,
    PageCheckpointFact,
    reconcile_caliber_observations,
    splice_targeted_page_rows,
)
from src.extraction.base.contribution import ResolvedStatementContribution
from src.extraction.base.coverage_types import (
    AccountCoverageCadence,
    AccountCoverageIssue,
    AccountCoverageIssueType,
    AccountCoverageListResponse,
    AccountCoverageResponse,
)
from src.extraction.base.issue_codes import (
    RunDiagnosticsSnapshot,
    RunFailureCode,
    StatementIssueCode,
    build_redacted_diagnostics,
    classify_run_failure_code,
    classify_statement_issue_codes,
)
from src.extraction.base.disposition import (
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
)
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
from src.extraction.base.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeCommand,
    supports_reviewed_statement_envelope,
)
from src.extraction.base.run_vocabulary import (
    ExtractionCaliber,
    RunActorKind,
    RunKind,
    RunState,
    RunTrigger,
)
from src.extraction.base.read_models import (
    AtomicPositionColumnLimits,
    AtomicPositionFact,
    AtomicTransactionView,
    StatementConfidenceRow,
    StatementDataQualityRow,
    StatementSummaryView,
    UploadedDocumentView,
)
from src.extraction.base.source_vocabulary import (
    AssetType,
    BankStatementStatus,
    DocumentStatus,
    DocumentType,
    Stage1Status,
    TransactionDirection,
)
from src.extraction.base.types import (
    DocumentSource,
    ExtractedTransactionRow,
    ParseJob,
    RetireStatementCommand,
    RetryableStatementIngestionError,
    RunHints,
    StatementIngestionConfigurationError,
    StatementIngestionOutcome,
    StatementIngestionStatus,
    extraction_artifact_dependency_digest,
)
from src.extraction.base.validation import (
    detect_balance_chain_break,
)
from src.extraction.extension.ai_settings import (
    classification_enabled,
    effective_classification,
)
from src.extraction.extension.brokerage_import_failure import (
    BROKERAGE_IMPORT_FAILED_MESSAGE,
    BROKERAGE_IMPORT_FAILURE_KEY,
    BROKERAGE_IMPORTABLE_STATUSES,
    brokerage_import_failure_reason,
    clear_brokerage_import_failure,
    record_brokerage_import_failure,
)
from src.extraction.extension.brokerage_positions import (
    BROKERAGE_POSITIONS_MISSING,
    BrokerageImportRejectedError,
    BrokeragePositionSnapshot,
    detect_broker,
    looks_like_brokerage_document,
    looks_like_brokerage_payload,
    parse_brokerage_csv_payload,
    parse_brokerage_positions,
)
from src.extraction.extension.brokerage_statement_payload import (
    brokerage_import_not_ready_reason,
    brokerage_payload_from_persisted_extraction,
    brokerage_payload_from_statement,
    reject_json_floats,
)
from src.extraction.extension.currencies import snapshot_currencies
from src.extraction.extension.currency_resolution import (
    resolve_ingest_currency,
)
from src.extraction.data.relational_lineage import (
    DEFAULT_MAX_DEPTH,
    EvidenceLineageBlocker,
    EvidenceLineageBundle,
    EvidenceLineageQueryError,
    EvidenceTraversalStep,
    RelationalLineageNode,
)
from src.extraction.extension.deduplication import (
    DeduplicationService,
    dual_write_layer2,
)
from src.extraction.extension.disposition_policy import (
    current_statement_disposition_policy_snapshot,
    statement_disposition_policy_for_user,
)
from src.extraction.extension.disposition_trace import (
    reviewed_intents_by_anchor,
)
from src.extraction.extension.extraction_trace import extraction_trace_policy_registry
from src.extraction.extension.prompts.csv_mapping import build_csv_mapping_prompt
from src.extraction.extension.prompts.statement import SYSTEM_PROMPT, get_parsing_prompt, hints_apply_to_file_type
from src.extraction.extension.read_ports import (
    atomic_position_column_limits,
    atomic_position_max_snapshot_date_scalar,
    batch_latest_atomic_positions_by_asset,
    count_pending_statement_summaries,
    get_latest_atomic_position_for_asset,
    insert_atomic_position_if_absent,
    list_active_statement_summaries_for_data_quality,
    list_atomic_position_asset_brokers_for_user,
    list_atomic_positions_for_user,
    list_latest_atomic_positions_by_asset_broker,
    list_statement_confidence_rows,
    release_atomic_positions_for_statement,
)
from src.extraction.extension.review_queue import (
    get_or_create_account,
)
from src.extraction.extension.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeConflict,
    confirm_reviewed_statement_envelope,
    current_reviewed_statement_envelope,
    get_current_statement_extraction_result,
    is_source_result_promoted_authoritative,
    list_statement_caliber_results,
    persist_caliber_observation_result,
    persist_statement_extraction_result,
)
from src.extraction.extension.service import ExtractionError, ExtractionService
from src.extraction.extension.source_lifecycle import release_file_of_removed_statements, retire_statement
from src.extraction.extension.statement_contribution import (
    list_statement_contributions,
    load_evidence_lineage,
    resolve_statement_contribution,
)
from src.extraction.extension.statement_parsing import (
    StatementIngestionUseCase,
    build_statement_ingestion_use_case,
    register_statement_source,
)
from src.extraction.extension.statement_parsing_supervisor import (
    reap_stale_parsing_runs,
)
from src.extraction.extension.statement_pipeline import (
    PENDING_PARSE_TASKS,
    resolve_uploaded_document,
    submit_classify_run,
    submit_parse_pipeline,
    track_parse_task,
    wait_for_parse_tasks,
)
from src.extraction.extension.shared_days import statements_of_one_history
from src.extraction.extension.statement_posting import (
    StatementPostingDependencies,
    assign_statement_account,
    create_statement_account_from_confirmation,
    create_uploading_statement,
    resolve_statement_base_currency,
    resolve_statement_posting_account,
)
from src.extraction.extension.statement_runs import (
    ActiveRunExists,
    HintsNotApplicable,
    StaleRun,
    StartedRun,
    StatementRunRecord,
    StatementStatusChanged,
    active_run_kinds,
    claim_run,
    create_run,
    fail_run,
    finish_run,
    get_active_run,
    heartbeat_run,
    list_runs,
    list_runs_page,
    lock_statement_for_run,
    reap_stale_runs,
    start_user_classify_run,
    start_user_extract_run,
)
from src.extraction.extension.statement_brokerage import (
    PreparedStatementBrokerageImport,
    execute_statement_brokerage_import,
    log_brokerage_import_failure,
    prepare_statement_brokerage_import,
)
from src.extraction.extension.statement_summary import (
    StatementEventSource,
    get_active_statement_by_id,
    get_statement_event_sources,
    has_duplicate_statement_hash,
    list_statements_page,
    list_user_statement_summaries,
    resolve_uploaded_documents_for_statements,
    summarize_statement_confidence_tiers,
)
from src.extraction.extension.statement_validation import (
    acquire_user_statement_approval_lock,
    conflict_resolution_is_current,
    find_other_account_statement_matches,
    other_account_matches_not_confirmed,
    pending_stage1_review_filter,
    resolve_statement_conflicts,
    resolve_statement_transactions,
    validate_balance_chain,
)
from src.extraction.extension.source_rows import (
    PrintedBalance,
    StatementFile,
    StatementRow,
    is_reading_statements,
    list_source_rows,
    read_statement_files,
    read_statement_rows,
)
from src.extraction.base.account_of_history import is_another, listing_goes_on
from src.extraction.base.shared_days import Listing
from src.extraction.extension.source_document_links import (
    list_atomic_txn_source_document_ids_batch,
)
from src.extraction.extension.statement_classification_run import execute_classify_run, judge_new_payers
from src.extraction.extension.statement_workflow import (
    analyze_tenant_tables,
    approve_statement_workflow,
    reject_statement_workflow,
)
from src.extraction.extension.transaction_membership import effective_statement_transaction_filter
from src.extraction.extension.uploaded_document_reads import (
    get_known_storage_paths,
    get_uploaded_document_filenames,
)

# All extraction ORM classes live under ``src.extraction.orm.*`` and register
# through ``register_orm()``; root ``__all__`` exports zero ORM table classes.
from src.extraction.data import (
    DEFAULT_STALE_AFTER_DAYS,
    StatementCoverageRow,
    get_account_statement_coverage,
)

__all__ = [
    "AccountCoverageCadence",
    "AccountCoverageIssue",
    "AccountCoverageIssueType",
    "AccountCoverageListResponse",
    "AccountCoverageResponse",
    "ActiveRunExists",
    "AssetType",
    "AtomicPositionColumnLimits",
    "AtomicPositionFact",
    "AtomicTransactionView",
    "BankStatementStatus",
    "BrokerageImportRejectedError",
    "BrokeragePositionSnapshot",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_STALE_AFTER_DAYS",
    "DeduplicationService",
    "DispositionMode",
    "DispositionPolicy",
    "DispositionStatus",
    "DocumentSource",
    "DocumentStatus",
    "DocumentType",
    "EvidenceLineageBlocker",
    "EvidenceLineageBundle",
    "EvidenceLineageQueryError",
    "EvidenceTraversalStep",
    "ExtractionError",
    "ExtractionService",
    "EconomicIntent",
    "ExtractionMethod",
    "ExtractedPositionFact",
    "ExtractedTransactionRow",
    "ExtractedTransactionFact",
    "JSON_MAX_TOKENS",
    "ParseJob",
    "PrintedBalance",
    "Listing",
    "StatementFile",
    "StatementRow",
    "is_another",
    "judge_new_payers",
    "listing_goes_on",
    "read_statement_files",
    "is_reading_statements",
    "list_source_rows",
    "read_statement_rows",
    "RelationalLineageNode",
    "RetryableStatementIngestionError",
    "RetireStatementCommand",
    "ReviewedStatementEnvelopeCommand",
    "ReviewedStatementEnvelopeConflict",
    "ResolvedStatementContribution",
    "RunActorKind",
    "RunDiagnosticsSnapshot",
    "RunFailureCode",
    "RunHints",
    "StatementIssueCode",
    "build_redacted_diagnostics",
    "classify_run_failure_code",
    "classify_statement_issue_codes",
    "RunKind",
    "RunState",
    "RunTrigger",
    "ExtractionCaliber",
    "SourceProvenance",
    "SYSTEM_PROMPT",
    "Stage1Status",
    "StaleRun",
    "StatementIngestionConfigurationError",
    "StatementIngestionOutcome",
    "StatementIngestionStatus",
    "StartedRun",
    "StatementRunRecord",
    "StatementStatusChanged",
    "StatementIngestionUseCase",
    "StatementBalanceFact",
    "StatementConfidenceRow",
    "StatementCoverageRow",
    "StatementDataQualityRow",
    "StatementEvidenceType",
    "StatementExtractionResult",
    "StatementPostingDependencies",
    "StatementSourceType",
    "StatementEventSource",
    "StatementSummaryView",
    "TransactionDirection",
    "UploadedDocumentView",
    "atomic_position_column_limits",
    "atomic_position_max_snapshot_date_scalar",
    "batch_latest_atomic_positions_by_asset",
    "count_pending_statement_summaries",
    "get_latest_atomic_position_for_asset",
    "insert_atomic_position_if_absent",
    "list_active_statement_summaries_for_data_quality",
    "list_atomic_positions_for_user",
    "list_latest_atomic_positions_by_asset_broker",
    "list_statement_confidence_rows",
    "BROKERAGE_IMPORT_FAILED_MESSAGE",
    "BROKERAGE_IMPORT_FAILURE_KEY",
    "BROKERAGE_IMPORTABLE_STATUSES",
    "BROKERAGE_POSITIONS_MISSING",
    "brokerage_import_failure_reason",
    "clear_brokerage_import_failure",
    "record_brokerage_import_failure",
    "brokerage_import_not_ready_reason",
    "detect_broker",
    "reject_json_floats",
    "brokerage_payload_from_persisted_extraction",
    "brokerage_payload_from_statement",
    "active_run_kinds",
    "approve_statement_workflow",
    "assign_statement_account",
    "claim_run",
    "classification_enabled",
    "read_account_institutions",
    "create_uploading_statement",
    "effective_classification",
    "hints_block",
    "resolve_statement_base_currency",
    "reviewed_intents_by_anchor",
    "statement_disposition_policy_for_user",
    "build_csv_mapping_prompt",
    "build_statement_ingestion_use_case",
    "confirm_reviewed_statement_envelope",
    "create_run",
    "create_statement_account_from_confirmation",
    "get_or_create_account",
    "current_reviewed_statement_envelope",
    "current_statement_disposition_policy_snapshot",
    "detect_balance_chain_break",
    "dual_write_layer2",
    "analyze_tenant_tables",
    "execute_classify_run",
    "extraction_artifact_dependency_digest",
    "extraction_trace_policy_registry",
    "fail_run",
    "find_other_account_statement_matches",
    "finish_run",
    "get_account_statement_coverage",
    "get_active_run",
    "get_known_storage_paths",
    "get_parsing_prompt",
    "get_current_statement_extraction_result",
    "is_source_result_promoted_authoritative",
    "get_active_statement_by_id",
    "get_statement_event_sources",
    "has_duplicate_statement_hash",
    "PreparedStatementBrokerageImport",
    "execute_statement_brokerage_import",
    "log_brokerage_import_failure",
    "prepare_statement_brokerage_import",
    "list_statements_page",
    "list_user_statement_summaries",
    "resolve_uploaded_documents_for_statements",
    "get_uploaded_document_filenames",
    "heartbeat_run",
    "HintsNotApplicable",
    "hints_apply_to_file_type",
    "list_runs",
    "list_runs_page",
    "lock_statement_for_run",
    "looks_like_brokerage_document",
    "looks_like_brokerage_payload",
    "other_account_matches_not_confirmed",
    "start_user_classify_run",
    "start_user_extract_run",
    "parse_brokerage_csv_payload",
    "parse_brokerage_positions",
    "pending_stage1_review_filter",
    "persist_caliber_observation_result",
    "persist_statement_extraction_result",
    "list_statement_caliber_results",
    "CaliberObservation",
    "CaliberReconciliationVerdict",
    "DiscrepancyTarget",
    "PageCheckpointFact",
    "reconcile_caliber_observations",
    "splice_targeted_page_rows",
    "reap_stale_runs",
    "resolve_statement_contribution",
    "list_statement_contributions",
    "load_evidence_lineage",
    "list_atomic_position_asset_brokers_for_user",
    "release_atomic_positions_for_statement",
    "reject_statement_workflow",
    "release_file_of_removed_statements",
    "retire_statement",
    "custody_account_type_of",
    "get_or_create_custody_account",
    "register_statement_source",
    "resolve_ingest_currency",
    "acquire_user_statement_approval_lock",
    "conflict_resolution_is_current",
    "resolve_statement_conflicts",
    "is_bank_custody_source",
    "coverage_bank_custody_account_ids",
    "extraction_account_deletion_blocker",
    "resolve_cash_flow_custody_ids",
    "list_atomic_txn_source_document_ids_batch",
    "resolve_statement_posting_account",
    "statements_of_one_history",
    "resolve_statement_transactions",
    "effective_statement_transaction_filter",
    "reap_stale_parsing_runs",
    "scan_balanced_json_candidates",
    "snapshot_currencies",
    "PENDING_PARSE_TASKS",
    "register_orm",
    "resolve_uploaded_document",
    "submit_classify_run",
    "submit_parse_pipeline",
    "track_parse_task",
    "wait_for_parse_tasks",
    "supports_reviewed_statement_envelope",
    "summarize_statement_confidence_tiers",
    "validate_balance_chain",
    "validation",
]

from src.extraction.extension.custody_binding import (
    coverage_bank_custody_account_ids,
    custody_account_type_of,
    extraction_account_deletion_blocker,
    get_or_create_custody_account,
    is_bank_custody_source,
    read_account_institutions,
    resolve_cash_flow_custody_ids,
)


def register_orm() -> None:
    """Register extraction ORM mappers on Base.metadata."""
    from src.extraction.orm import (  # noqa: F401
        bank_custody_binding as _bank_custody_binding,
        layer1 as _layer1,
        layer2 as _layer2,
        retired_evidence_graph as _retired_evidence_graph,
        reviewed_statement_envelope as _reviewed_statement_envelope,
        source_row as _source_row,
        statement_run as _statement_run,
        statement_summary as _statement_summary,
        tenant_scope_triggers as _tenant_scope_triggers,
    )
