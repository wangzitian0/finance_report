"""Reconciliation base domain enums and shared types."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from uuid import UUID


class ReconciliationStatus(str, Enum):
    """Match status for reconciliation results."""

    AUTO_ACCEPTED = "auto_accepted"
    PENDING_REVIEW = "pending_review"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class FxConversionFact:
    """Read-only projection of a recorded cross-currency conversion."""

    user_id: UUID
    from_account_id: UUID
    to_account_id: UUID
    amount_from: Decimal
    currency_from: str
    amount_to: Decimal
    currency_to: str
    rate: Decimal
    fee: Decimal | None
    fee_currency: str | None
    conversion_date: date
    from_journal_entry_id: UUID | None
    to_journal_entry_id: UUID | None
