"""Pydantic schemas for document extraction API."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.extraction import (
    AccountCoverageCadence as AccountCoverageCadence,
    AccountCoverageIssue as AccountCoverageIssue,
    AccountCoverageIssueType as AccountCoverageIssueType,
    AccountCoverageListResponse as AccountCoverageListResponse,
    AccountCoverageResponse as AccountCoverageResponse,
    BankStatementStatus,
    RunHints,
    StatementIssueCode,
    StatementRunRecord,
    classify_statement_issue_codes,
)
from src.schemas.base import ListResponse, default_list

if TYPE_CHECKING:
    from src.extraction import AtomicTransactionView, StatementSummaryView, UploadedDocumentView


class StatementAccountRequest(BaseModel):
    """Which account a statement file is of."""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID


class StatementRunRequest(BaseModel):
    """Run the extraction or the classification of a statement again, with optional hints (#2994).

    The actor of the run comes from the authenticated principal. The body cannot set it.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["extract", "classify"] = "extract"
    hints: RunHints = Field(
        default_factory=RunHints,
        description="Keywords and a note that guide the run. Empty hints leave the prompt unchanged.",
    )


class AtomicTransactionResponse(BaseModel):
    id: UUID
    statement_id: UUID | None = None
    source_row: Annotated[int, Field(ge=1)] | None = None
    txn_date: date
    description: str
    amount: Decimal
    direction: str
    reference: str | None = None
    currency: str | None = None
    balance_after: Decimal | None = None
    to_confirm: bool = Field(
        default=False, description="The row is in the books with a category that nobody is sure of."
    )
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_atomic(
        cls,
        txn: AtomicTransactionView,
        statement_id: UUID | None = None,
        source_row: int | None = None,
        to_confirm: bool = False,
    ) -> AtomicTransactionResponse:
        return cls(
            id=txn.id,
            statement_id=statement_id,
            source_row=source_row if source_row is not None else getattr(txn, "source_row", None),
            txn_date=txn.txn_date,
            description=txn.description,
            amount=txn.amount,
            direction=txn.direction.value if hasattr(txn.direction, "value") else txn.direction,
            reference=txn.reference,
            currency=txn.currency,
            balance_after=txn.balance_after,
            to_confirm=to_confirm,
            created_at=txn.created_at,
            updated_at=txn.updated_at,
        )


class BankStatementListItemResponse(BaseModel):
    id: UUID
    user_id: UUID
    account_id: UUID | None
    file_path: str
    original_filename: str
    institution: str | None
    account_last4: str | None
    currency: str | None
    period_start: date | None
    period_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    status: BankStatementStatus
    confidence_score: int | None
    balance_validated: bool | None
    validation_error: str | None
    active_run_kind: str | None = Field(
        default=None,
        description="The kind of the requested or running run of the statement. The routes that read a statement fill it.",
    )
    issue_codes: list[StatementIssueCode] = Field(
        default_factory=list,
        description="Typed review, balance, and confirmation blockers derived from persisted statement state.",
    )
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class QuarantinedTransactionPreview(BaseModel):
    source_row: int = Field(ge=1)
    txn_date: date
    description: str
    amount: Decimal
    direction: str
    currency: str | None = None
    balance_after: Decimal | None = None


class StatementCurrencyBalance(BaseModel):
    """One currency of a file: opening and closing as printed, and what the rows lead to from the opening."""

    currency: str
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    rows_lead_to: Decimal | None


class BankStatementResponse(BankStatementListItemResponse):
    balances: list[StatementCurrencyBalance] = default_list()
    transactions: list[AtomicTransactionResponse] = default_list()
    quarantined_transactions: list[QuarantinedTransactionPreview] = default_list()


def _statement_issue_codes_from_summary(
    summary: StatementSummaryView, *, is_brokerage: bool
) -> list[StatementIssueCode]:
    if summary.status not in (
        BankStatementStatus.PARSED,
        BankStatementStatus.REJECTED,
        BankStatementStatus.APPROVED,
    ):
        return []
    missing_facts: list[str] = []
    if not (summary.institution or "").strip():
        missing_facts.append("institution")
    if not (summary.currency or "").strip() and not summary.currency_balances:
        missing_facts.append("statement_currency")
    if summary.period_start is None or summary.period_end is None:
        missing_facts.append("period")
    if (
        not is_brokerage
        and summary.opening_balance is None
        and summary.closing_balance is None
        and not summary.currency_balances
    ):
        missing_facts.append("balances")
    return classify_statement_issue_codes(
        missing_facts=missing_facts,
        balance_validated=summary.balance_validated,
        has_account=summary.account_id is not None,
        validation_error=summary.validation_error,
    )


def compose_statement_list_item_response(
    summary: StatementSummaryView,
    uploaded_document: UploadedDocumentView | None,
) -> BankStatementListItemResponse:
    file_path = uploaded_document.file_path if uploaded_document else ""
    original_filename = uploaded_document.original_filename if uploaded_document else ""
    metadata = getattr(summary, "extraction_metadata", None) or {}
    is_brokerage = metadata.get("is_brokerage") is True
    return BankStatementListItemResponse(
        id=summary.id,
        user_id=summary.user_id,
        account_id=summary.account_id,
        file_path=file_path or "",
        original_filename=original_filename or "",
        institution=summary.institution,
        account_last4=summary.account_last4,
        currency=summary.currency,
        period_start=summary.period_start,
        period_end=summary.period_end,
        opening_balance=summary.opening_balance,
        closing_balance=summary.closing_balance,
        status=summary.status,
        confidence_score=summary.confidence_score,
        balance_validated=summary.balance_validated,
        validation_error=summary.validation_error,
        issue_codes=_statement_issue_codes_from_summary(summary, is_brokerage=is_brokerage),
        created_at=summary.created_at,
        updated_at=summary.updated_at,
    )


def compose_statement_response(
    summary: StatementSummaryView,
    uploaded_document: UploadedDocumentView | None,
    atomic_txns: Sequence[AtomicTransactionView],
    balances: Sequence[Mapping[str, object]] = (),
    to_confirm: Collection[UUID] = (),
) -> BankStatementResponse:
    base_item = compose_statement_list_item_response(summary, uploaded_document)
    raw_quarantined = (getattr(summary, "extraction_metadata", None) or {}).get("quarantined_transactions")
    quarantined_previews = [
        QuarantinedTransactionPreview.model_validate(item)
        for item in (raw_quarantined if isinstance(raw_quarantined, list) else [])
        if isinstance(item, Mapping)
    ]
    return BankStatementResponse(
        **base_item.model_dump(),
        balances=[StatementCurrencyBalance.model_validate(of) for of in balances],
        transactions=[
            AtomicTransactionResponse.from_atomic(
                txn,
                summary.id,
                source_row=getattr(txn, "source_row", idx + 1),
                to_confirm=txn.id in to_confirm,
            )
            for idx, txn in enumerate(atomic_txns)
        ],
        quarantined_transactions=quarantined_previews,
    )


BankStatementListResponse = ListResponse[BankStatementListItemResponse]
StatementRunListResponse = ListResponse[StatementRunRecord]
