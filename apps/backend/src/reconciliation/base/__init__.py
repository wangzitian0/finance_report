"""Reconciliation base layer (pure value objects and repository port)."""

from src.reconciliation.base.classification_vocabulary import (
    AppliedAccountClassificationStat,
    ClassificationStatus,
    RuleType,
)
from src.reconciliation.base.config import (
    DEFAULT_CONFIG,
    MAX_COMBINATION_CANDIDATES,
    MatchCandidate,
    ReconciliationConfig,
)
from src.reconciliation.base.entry_claims import EntryClaims
from src.reconciliation.base.errors import (
    AdjustmentValidationError,
    AmountMismatchError,
    CheckResolutionAction,
    ConsistencyCheckNotFoundError,
    EntryCreationError,
    InvalidCheckActionError,
    MatchNotFoundError,
    ReconciliationError,
    ReviewedDispositionError,
    SharedEntryCorrectionError,
    UnresolvedConsistencyChecksError,
)
from src.reconciliation.base.prompts import (
    RECONCILIATION_SEMANTIC_PROMPT,
    build_reconciliation_prompt,
)
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.base.reviewed_disposition import (
    ReviewedDispositionCommand,
    ReviewedDispositionLeg,
    ReviewedSplitCommand,
)
from src.reconciliation.base.scoring_engine import detect_transfer_pattern
from src.reconciliation.base.types import FxConversionFact, ReconciliationStatus

__all__ = [
    "AdjustmentValidationError",
    "AmountMismatchError",
    "AppliedAccountClassificationStat",
    "CheckResolutionAction",
    "ClassificationStatus",
    "ConsistencyCheckNotFoundError",
    "DEFAULT_CONFIG",
    "EntryClaims",
    "EntryCreationError",
    "FxConversionFact",
    "InvalidCheckActionError",
    "MAX_COMBINATION_CANDIDATES",
    "MatchNotFoundError",
    "MatchCandidate",
    "RECONCILIATION_SEMANTIC_PROMPT",
    "ReconciliationConfig",
    "ReconciliationError",
    "ReviewedDispositionError",
    "ReconciliationRepository",
    "ReconciliationStatus",
    "ReviewedDispositionCommand",
    "ReviewedDispositionLeg",
    "ReviewedSplitCommand",
    "RuleType",
    "SharedEntryCorrectionError",
    "UnresolvedConsistencyChecksError",
    "build_reconciliation_prompt",
    "detect_transfer_pattern",
]
