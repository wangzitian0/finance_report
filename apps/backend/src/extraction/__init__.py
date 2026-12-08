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
from src.extraction.base.events import StatementApproved
from src.extraction.base.disposition import (
    DispositionCommand,
    DispositionContext,
    DispositionDecision,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementTransaction,
    intent_matches_counter_account,
)
from src.extraction.base.result import (
    SOURCE_CAPABILITIES,
    ExtractedPositionFact,
    ExtractedTransactionFact,
    ExtractionMethod,
    SourceCapability,
    SourceCapabilityStatus,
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
from src.extraction.base.source_vocabulary import (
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
    StatementPostingOutcome,
    StatementPostingStatus,
    extraction_artifact_dependency_digest,
)
from src.extraction.base.validation import (
    detect_balance_chain_break,
)
from src.extraction.base.ai_settings import (
    evaluate_auto_accept_preference as auto_accept_preference,
)
from src.extraction.extension.ai_settings import (
    auto_accept_enabled,
    classification_enabled,
    effective_auto_accept,
    effective_classification,
    effective_reconciliation,
    reconciliation_enabled,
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
    CurrencyUnresolvedError,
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
    ensure_txn_source_document_links,
)
from src.extraction.extension.disposition_policy import (
    AUTO_ACCEPT_POLICY_VERSION,
    current_statement_disposition_policy_snapshot,
    statement_disposition_policy_for_user,
)
from src.extraction.extension.disposition_trace import (
    DispositionTraceInput,
    build_disposition_trace_records,
    emit_disposition_trace_records,
    emit_disposition_trace_records_many,
)
from src.extraction.extension.extraction_trace import extraction_trace_policy_registry
from src.extraction.extension.prompts.csv_mapping import build_csv_mapping_prompt
from src.extraction.extension.prompts.statement import SYSTEM_PROMPT, get_parsing_prompt, hints_apply_to_file_type
from src.extraction.extension.review_queue import (
    StatementEntryRequest,
    create_entries_from_txns,
    create_entry_from_txn,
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
from src.extraction.extension.source_lifecycle import retire_statement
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
from src.extraction.extension.statement_posting import (
    StatementPostingDependencies,
    assign_statement_account,
    auto_create_posted_entries_for_statement,
    clear_statement_economic_review_notice,
    create_statement_account_from_confirmation,
    create_uploading_statement,
    legacy_entry_txn_ids,
    mark_statement_economic_review_required,
    posted_entry_txn_ids,
    posting_count_or_conflict,
    resolve_statement_base_currency,
    resolve_statement_posting_account,
    validate_statement_period_unique,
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
    same_prompt_classify_run_ids,
    start_user_classify_run,
    start_user_extract_run,
)
from src.extraction.extension.statement_brokerage import (
    PreparedStatementBrokerageImport,
    execute_statement_brokerage_import,
    import_statement_brokerage_positions,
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
    resolve_custody_account_id,
    resolve_uploaded_documents_for_statements,
)
from src.extraction.extension.statement_validation import (
    find_other_account_statement_matches,
    find_statement_review_conflicts,
    other_account_matches_not_confirmed,
    pending_stage1_review_filter,
    resolve_statement_conflicts,
    resolve_statement_transactions,
    validate_balance_chain,
)
from src.extraction.extension.statement_classification_run import execute_classify_run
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

# ORM models owned by this package (moved from src/models, #1675); imported
# eagerly so importing the package registers the mappers on Base.metadata.
# Downstream domains that read these facts import the published names below
# (by id-column reference — Decision B); the source-document link tables and
# rule/report internals stay unpublished.
from src.extraction.orm import retired_evidence_graph as _retired_evidence_graph  # noqa: F401  (Expand/Contract Step 1 tombstone)
from src.extraction.orm import tenant_scope_triggers as _tenant_scope_triggers  # noqa: F401  (trigger DDL)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AssetType, AtomicPosition, AtomicTransaction
from src.extraction.orm.reviewed_statement_envelope import (  # noqa: F401  (mapper registration)
    ReviewedStatementEnvelope,
    StatementExtractionResultRecord,
)
from src.extraction.orm.statement_run import StatementRun as _StatementRun  # noqa: F401  (mapper registration)
from src.extraction.orm.statement_summary import StatementSummary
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
    "AtomicPosition",
    "AtomicTransaction",
    "BankStatementStatus",
    "BrokerageImportRejectedError",
    "BrokeragePositionSnapshot",
    "CurrencyUnresolvedError",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_STALE_AFTER_DAYS",
    "DeduplicationService",
    "DispositionCommand",
    "DispositionContext",
    "DispositionDecision",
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
    "IntentProposal",
    "IntentProposalOrigin",
    "JSON_MAX_TOKENS",
    "ParseJob",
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
    "SourceCapability",
    "SOURCE_CAPABILITIES",
    "SourceCapabilityStatus",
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
    "StatementCoverageRow",
    "StatementEvidenceType",
    "StatementExtractionResult",
    "StatementPostingDependencies",
    "StatementPostingOutcome",
    "StatementPostingStatus",
    "StatementSourceType",
    "StatementTransaction",
    "StatementEventSource",
    "StatementSummary",
    "TransactionDirection",
    "UploadedDocument",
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
    "AUTO_ACCEPT_POLICY_VERSION",
    "DispositionTraceInput",
    "StatementApproved",
    "StatementEntryRequest",
    "active_run_kinds",
    "approve_statement_workflow",
    "assign_statement_account",
    "auto_accept_enabled",
    "auto_create_posted_entries_for_statement",
    "auto_accept_preference",
    "claim_run",
    "classification_enabled",
    "clear_statement_economic_review_notice",
    "create_entries_from_txns",
    "create_uploading_statement",
    "emit_disposition_trace_records_many",
    "ensure_txn_source_document_links",
    "effective_auto_accept",
    "effective_classification",
    "effective_reconciliation",
    "hints_block",
    "intent_matches_counter_account",
    "legacy_entry_txn_ids",
    "mark_statement_economic_review_required",
    "posted_entry_txn_ids",
    "reconciliation_enabled",
    "resolve_statement_base_currency",
    "statement_disposition_policy_for_user",
    "validate_statement_period_unique",
    "build_csv_mapping_prompt",
    "build_disposition_trace_records",
    "build_statement_ingestion_use_case",
    "confirm_reviewed_statement_envelope",
    "create_entry_from_txn",
    "create_run",
    "create_statement_account_from_confirmation",
    "get_or_create_account",
    "current_reviewed_statement_envelope",
    "current_statement_disposition_policy_snapshot",
    "detect_balance_chain_break",
    "dual_write_layer2",
    "emit_disposition_trace_records",
    "analyze_tenant_tables",
    "execute_classify_run",
    "extraction_artifact_dependency_digest",
    "extraction_trace_policy_registry",
    "fail_run",
    "find_other_account_statement_matches",
    "find_statement_review_conflicts",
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
    "import_statement_brokerage_positions",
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
    "posting_count_or_conflict",
    "reap_stale_runs",
    "resolve_statement_contribution",
    "list_statement_contributions",
    "load_evidence_lineage",
    "reject_statement_workflow",
    "retire_statement",
    "resolve_custody_account_id",
    "register_statement_source",
    "resolve_ingest_currency",
    "resolve_statement_conflicts",
    "is_bank_custody_source",
    "is_custody_account_clause",
    "coverage_bank_custody_account_ids",
    "extraction_account_deletion_blocker",
    "resolve_cash_flow_custody_ids",
    "resolve_statement_posting_account",
    "resolve_statement_transactions",
    "effective_statement_transaction_filter",
    "reap_stale_parsing_runs",
    "same_prompt_classify_run_ids",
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
    "validate_balance_chain",
    "validation",
]

from src.extraction.data.account_coverage import is_custody_account_clause
from src.extraction.extension.custody_binding import (
    coverage_bank_custody_account_ids,
    extraction_account_deletion_blocker,
    is_bank_custody_source,
    resolve_cash_flow_custody_ids,
)
from src.extraction.orm.bank_custody_binding import BankCustodyBinding as _BankCustodyBinding  # noqa: F401


def register_orm() -> None:
    """Register extraction ORM mappers on Base.metadata."""
    from src.extraction.orm import (  # noqa: F401
        bank_custody_binding as _bank_custody_binding,
        layer1 as _layer1,
        layer2 as _layer2,
        reviewed_statement_envelope as _reviewed_statement_envelope,
        statement_run as _statement_run,
        statement_summary as _statement_summary,
    )
