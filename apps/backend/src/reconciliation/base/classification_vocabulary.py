"""Pure classification vocabulary shared by rules, drafts, and persistence mappings."""

from enum import Enum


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
