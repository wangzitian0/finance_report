"""Pure classification vocabulary shared by rules, drafts, and persistence mappings."""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from uuid import UUID


class RuleType(str, Enum):
    """Type of classification rule."""

    KEYWORD_MATCH = "keyword_match"
    REGEX_MATCH = "regex_match"
    ML_MODEL = "ml_model"


class ClassificationStatus(str, Enum):
    """Status of transaction classification."""

    DRAFT = "draft"
    APPLIED = "applied"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class AppliedAccountClassificationStat:
    """Per-account applied classification count and score aggregate."""

    account_id: UUID
    classified_count: int
    scored_count: int
    confidence_sum: Decimal
