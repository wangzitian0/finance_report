"""Pure command shape for a human-reviewed source disposition."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from src.extraction import EconomicIntent


def _check_rationale(rationale: str) -> None:
    if not rationale.strip():
        raise ValueError("Review rationale is required")
    if len(rationale) > 500:
        raise ValueError("Review rationale must be at most 500 characters")


@dataclass(frozen=True, slots=True)
class ReviewedDispositionCommand:
    """Human-reviewed economic meaning required before a source entry is posted."""

    intent: EconomicIntent
    counter_account_id: UUID
    category: str | None
    rationale: str

    def __post_init__(self) -> None:
        if not isinstance(self.intent, EconomicIntent):
            raise TypeError("intent must be an EconomicIntent")
        _check_rationale(self.rationale)
        if self.category is not None and not self.category.strip():
            raise ValueError("Category cannot be blank")


@dataclass(frozen=True, slots=True)
class ReviewedDispositionLeg:
    """One share of a row that a person divides: an account, its meaning and its amount."""

    account_id: UUID
    intent: EconomicIntent
    amount: Decimal
    category: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.intent, EconomicIntent):
            raise TypeError("intent must be an EconomicIntent")
        if not isinstance(self.amount, Decimal) or self.amount <= 0 or self.amount != round(self.amount, 2):
            raise ValueError("A leg amount must be a positive Decimal with at most two decimal places")
        if self.category is not None and not self.category.strip():
            raise ValueError("Category cannot be blank")


@dataclass(frozen=True, slots=True)
class ReviewedSplitCommand:
    """A human-reviewed division of one row over several accounts, posted as one entry."""

    legs: tuple[ReviewedDispositionLeg, ...]
    rationale: str

    def __post_init__(self) -> None:
        if len(self.legs) < 2:
            raise ValueError("A split needs at least two legs")
        _check_rationale(self.rationale)
