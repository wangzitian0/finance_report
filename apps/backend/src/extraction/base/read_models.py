"""Pure L3 read-model value objects and structural views for extraction read ports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from src.extraction.base.source_vocabulary import AssetType, BankStatementStatus, TransactionDirection


@dataclass(frozen=True, slots=True)
class AtomicPositionFact:
    """Read projection of a persisted atomic position snapshot."""

    id: UUID
    snapshot_date: date
    asset_identifier: str
    broker: str | None
    quantity: Decimal
    market_value: Decimal
    cost_basis: Decimal | None
    unit_cost: Decimal | None
    currency: str
    asset_type: AssetType | None
    sector: str | None
    geography: str | None
    source_documents: dict[str, Any] | list[Any] | None


@dataclass(frozen=True, slots=True)
class AtomicPositionColumnLimits:
    """Persisted string length and numeric precision bounds for position snapshots."""

    str_lengths: dict[str, int | None]
    numeric_precisions: dict[str, tuple[int, int] | None]


@dataclass(frozen=True, slots=True)
class StatementDataQualityRow:
    """Read projection of a non-retired statement summary for reporting data quality."""

    status: BankStatementStatus
    period_start: date | None
    period_end: date | None
    account_id: UUID | None
    institution: str | None
    account_last4: str | None
    closing_balance: Decimal | None
    effective_opening_balance_amount: Decimal | None
    currency: str | None
    uploaded_document_id: UUID | None
    file_hash: str | None
    chain_sort_key: tuple[date, date, str]
    caliber_agreed: bool | None = None
    confidence_score: int | None = None

    def effective_opening_balance(self) -> Decimal | None:
        """Return effective opening balance from the statement snapshot."""
        return self.effective_opening_balance_amount


@dataclass(frozen=True, slots=True)
class StatementConfidenceRow:
    """Read projection of statement summary confidence fields for feedback replay."""

    status: BankStatementStatus
    confidence_score: int | None
    balance_validated: bool | None


@dataclass(frozen=True, slots=True)
class AtomicOutflow:
    """One earlier money-out fact, as anomaly detection compares it."""

    id: UUID
    txn_date: date
    amount: Decimal
    description: str


@dataclass(frozen=True, slots=True)
class AtomicTransactionAnomalyMetrics:
    """Aggregated history metrics for transaction anomaly detection."""

    avg_amount: Decimal | None
    same_day_desc_count: int
    recent_desc_count: int
    prior_outflows: tuple[AtomicOutflow, ...] = ()


class AtomicTransactionView(Protocol):
    """Structural view of an atomic transaction exposed to consumers."""

    id: UUID
    user_id: UUID
    txn_date: date
    description: str
    amount: Decimal
    direction: TransactionDirection
    reference: str | None
    currency: str
    balance_after: Decimal | None
    source_documents: Any
    created_at: datetime
    updated_at: datetime


class UploadedDocumentView(Protocol):
    """Structural view of an uploaded document exposed to transport composition."""

    file_path: str
    original_filename: str


class StatementSummaryView(Protocol):
    """Structural view of a statement summary exposed to transport composition."""

    id: UUID
    user_id: UUID
    account_id: UUID | None
    current_extraction_result_id: UUID | None
    file_hash: str
    institution: str | None
    account_last4: str | None
    currency: str | None
    currency_balances: list[Any] | None
    period_start: date | None
    period_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    manual_opening_balance: Decimal | None
    status: BankStatementStatus
    stage1_status: Any
    stage1_reviewed_at: datetime | None
    stage1_conflicts_resolved_at: datetime | None
    confidence_score: int | None
    balance_validated: bool | None
    validation_error: str | None
    extraction_metadata: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


__all__ = [
    "AtomicPositionColumnLimits",
    "AtomicPositionFact",
    "AtomicOutflow",
    "AtomicTransactionAnomalyMetrics",
    "AtomicTransactionView",
    "StatementConfidenceRow",
    "StatementDataQualityRow",
    "StatementSummaryView",
    "UploadedDocumentView",
]
