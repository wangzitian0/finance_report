"""``extraction.base`` — pure extraction values and validation calculus.

Pure functions over parsed payloads (dicts/Decimals): per-currency balance
closure, balance-chain continuity, and confidence breakdown scoring.
No ORM, no network, no LLM — the extension pipeline calls DOWN into these.
"""

from __future__ import annotations

from src.extraction.base.ai_settings import (
    AiSettingsDefaults,
    evaluate_auto_accept_preference,
    evaluate_classification_enabled,
    evaluate_effective_auto_accept,
    evaluate_reconciliation_enabled,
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
    DispositionCommand,
    DispositionContext,
    DispositionDecision,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementDispositionPolicySnapshot,
    StatementTransaction,
)
from src.extraction.base.read_models import (
    AtomicPositionColumnLimits,
    AtomicPositionFact,
    AtomicOutflow,
    AtomicTransactionAnomalyMetrics,
    AtomicTransactionView,
    StatementConfidenceRow,
    StatementDataQualityRow,
    StatementSummaryView,
    UploadedDocumentView,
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
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.base.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeCommand,
    supports_reviewed_statement_envelope,
)
from src.extraction.base.types import (
    DocumentSource,
    ExtractedTransactionRow,
    ParseJob,
    RetryableStatementIngestionError,
    StatementIngestionConfigurationError,
    StatementIngestionError,
    StatementIngestionOutcome,
    StatementIngestionStatus,
    extract_source_document_ids,
)

__all__ = [
    "AccountCoverageCadence",
    "AccountCoverageIssue",
    "AccountCoverageIssueType",
    "AccountCoverageListResponse",
    "AccountCoverageResponse",
    "AiSettingsDefaults",
    "AtomicPositionColumnLimits",
    "AtomicPositionFact",
    "AtomicOutflow",
    "AtomicTransactionAnomalyMetrics",
    "AtomicTransactionView",
    "DispositionCommand",
    "evaluate_auto_accept_preference",
    "evaluate_classification_enabled",
    "evaluate_effective_auto_accept",
    "evaluate_reconciliation_enabled",
    "DispositionContext",
    "DispositionDecision",
    "DispositionMode",
    "DispositionPolicy",
    "DispositionStatus",
    "DocumentSource",
    "EconomicIntent",
    "ExtractionMethod",
    "ExtractedPositionFact",
    "ExtractedTransactionRow",
    "ExtractedTransactionFact",
    "extract_source_document_ids",
    "IntentProposal",
    "IntentProposalOrigin",
    "ParseJob",
    "RetryableStatementIngestionError",
    "ResolvedStatementContribution",
    "ReviewedStatementEnvelopeCommand",
    "RunDiagnosticsSnapshot",
    "RunFailureCode",
    "StatementIssueCode",
    "build_redacted_diagnostics",
    "classify_run_failure_code",
    "classify_statement_issue_codes",
    "SourceCapability",
    "SOURCE_CAPABILITIES",
    "SourceCapabilityStatus",
    "SourceProvenance",
    "StatementBalanceFact",
    "StatementConfidenceRow",
    "StatementDataQualityRow",
    "StatementExtractionResult",
    "StatementIngestionConfigurationError",
    "StatementIngestionError",
    "StatementIngestionOutcome",
    "StatementIngestionStatus",
    "StatementDispositionPolicySnapshot",
    "StatementSourceType",
    "StatementSummaryView",
    "StatementTransaction",
    "UploadedDocumentView",
    "supports_reviewed_statement_envelope",
]
