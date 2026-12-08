"""``src.audit`` — the number-governor's published package surface.

Re-exports the Shared-Kernel value objects and the TraceRecord assurance
boundary documented in ``common/audit/readme.md``. Domain-specific errors and
wire helpers mostly stay under their submodules because names collide; only the
collision-free cross-package interface is published here (#1421, #1610).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# Eager mapper registration for Base.metadata discovery when SQLAlchemy is installed.
try:
    from src.audit import orm as _orm  # noqa: F401
except ModuleNotFoundError as exc:
    if not (exc.name and exc.name.startswith("sqlalchemy")):
        raise
    _orm = None  # type: ignore[assignment]
from src.audit.base.terminal_audit import TerminalAuditSpec
from src.audit.base.trace import (
    DeclarativeTracePolicy,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicy,
    TraceDecisionPolicyRegistry,
    TraceDecisionRef,
    TraceLineage,
    TraceRecord,
    TraceRecordType,
    TraceRecordValidationError,
    TraceResult,
    TraceScope,
    TraceScopeKind,
    TraceTargetClass,
    VersionedTraceRef,
    combine_independent_observation_scores,
)
from src.audit.base.trace_repository import TraceDecisionHead
from src.audit.data import TraceConfidenceProjection
from src.audit.digest import canonical_json_digest, text_digest
from src.audit.extension import (
    TERMINAL_AUDIT_POLICY_VERSION,
    SqlTraceRecordRepository,
    TerminalAuditVerifier,
    TraceEmitter,
    TraceJUnitAdapter,
    TraceRecordCodec,
    TraceRecordPersistenceError,
    current_authoritative_trace_decision_projection,
    current_authoritative_trace_decisions,
    shared_current_authority,
    trace_decision_projection,
)
from src.audit.money import (
    Currency,
    CurrencyBalance,
    CurrencyBalances,
    ExchangeRate,
    Money,
)
from src.audit.money.adopt import balance_check
from src.audit.money.convert import convert
from src.audit.money.currency import normalize_currency_code
from src.audit.money.errors import InvalidCurrencyError, MoneyError
from src.audit.money.rounding import to_money
from src.audit.base.promotion import (
    RECONCILIATION_AUTO_ACCEPT_SCORE,
    RECONCILIATION_REVIEW_SCORE,
    STATEMENT_BALANCE_TOLERANCE,
    InvariantResult,
    PromotionDecision,
    PromotionVerdict,
)
from src.audit.extension.promotion import evaluate_promotion, tier_rank
from src.audit.quantity import Quantity, Unit
from src.audit.ratio import Ratio
from src.audit.unit_price import UNIT_PRICE_QUANTUM, UnitPrice

if TYPE_CHECKING:
    from src.audit.source_type_priority import (
        STATEMENT_SOURCE_TYPES,
        DataProvenance,
        JournalEntrySourceType,
        SourceTypeDowngradeError,
        is_user_data_source_type,
        normalize_source_type,
        promote_entries_source_type,
        promote_entry_source_type,
        source_type_rank,
        source_type_tiebreak_key,
        statement_source_values,
    )

__all__ = [
    "TERMINAL_AUDIT_POLICY_VERSION",
    "CurrencyBalance",
    "CurrencyBalances",
    "Currency",
    "InvalidCurrencyError",
    "MoneyError",
    "balance_check",
    "convert",
    "normalize_currency_code",
    "to_money",
    "canonical_json_digest",
    "text_digest",
    "ExchangeRate",
    "Money",
    "RECONCILIATION_AUTO_ACCEPT_SCORE",
    "RECONCILIATION_REVIEW_SCORE",
    "STATEMENT_BALANCE_TOLERANCE",
    "STATEMENT_SOURCE_TYPES",
    "DataProvenance",
    "JournalEntrySourceType",
    "SourceTypeDowngradeError",
    "InvariantResult",
    "PromotionDecision",
    "PromotionVerdict",
    "evaluate_promotion",
    "tier_rank",
    "TerminalAuditSpec",
    "TerminalAuditVerifier",
    "DeclarativeTracePolicy",
    "TraceAuthorityProfile",
    "TraceCausality",
    "TraceConfidenceProjection",
    "TraceDecisionOutcome",
    "TraceDecisionRef",
    "TraceDecisionPolicy",
    "TraceDecisionPolicyRegistry",
    "TraceDecisionHead",
    "TraceRecord",
    "TraceRecordCodec",
    "TraceRecordPersistenceError",
    "current_authoritative_trace_decision_projection",
    "current_authoritative_trace_decisions",
    "shared_current_authority",
    "trace_decision_projection",
    "TraceRecordType",
    "TraceRecordValidationError",
    "TraceResult",
    "TraceScope",
    "TraceScopeKind",
    "TraceTargetClass",
    "TraceEmitter",
    "TraceJUnitAdapter",
    "TraceLineage",
    "SqlTraceRecordRepository",
    "VersionedTraceRef",
    "combine_independent_observation_scores",
    "Quantity",
    "Ratio",
    "Unit",
    "UNIT_PRICE_QUANTUM",
    "UnitPrice",
    "is_user_data_source_type",
    "normalize_source_type",
    "promote_entries_source_type",
    "promote_entry_source_type",
    "register_orm",
    "source_type_rank",
    "source_type_tiebreak_key",
    "statement_source_values",
]


def register_orm() -> None:
    """Register audit ORM mappers on Base.metadata."""
    from src.audit import orm as _orm  # noqa: F401


_SOURCE_TYPE_NAMES = {
    "STATEMENT_SOURCE_TYPES",
    "DataProvenance",
    "JournalEntrySourceType",
    "SourceTypeDowngradeError",
    "is_user_data_source_type",
    "normalize_source_type",
    "promote_entries_source_type",
    "promote_entry_source_type",
    "source_type_rank",
    "source_type_tiebreak_key",
    "statement_source_values",
}


def __getattr__(name: str):
    if name in _SOURCE_TYPE_NAMES:
        from src.audit import source_type_priority as _mod

        value = getattr(_mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'src.audit' has no attribute {name!r}")
