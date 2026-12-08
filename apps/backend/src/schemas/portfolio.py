"""Pydantic transport schemas for portfolio management (re-exporting portfolio base VOs)."""

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from src.extraction import reject_json_floats
from src.portfolio import (
    CostBasisMethod,
    HoldingResponse,
    InvestmentPerformanceAllocationRow,
    InvestmentPerformanceDataFreshness,
    InvestmentPerformanceHoldingRow,
    InvestmentPerformanceMarketValuationSelection,
    InvestmentPerformanceReportScheduleResponse,
    NonNegInt,
    OptionalRate,
    PortfolioSummaryDashboardResponse,
    PortfolioSummaryResponse,
    PortfolioVerificationState,
    PositionStatus,
)
from src.schemas.base import (
    CurrencyCode,
    ListResponse,
    MoneyAmount,
    Quantity,
    default_list,
)


class HoldingsListResponse(ListResponse[HoldingResponse]):
    warnings: list[dict[str, str]] = default_list()


class CostBasisMethodUpdateResponse(BaseModel):
    updated_count: int
    cost_basis_method: CostBasisMethod


class DividendEventResponse(BaseModel):
    id: UUID
    ex_date: date
    pay_date: date
    amount: MoneyAmount
    currency: CurrencyCode
    reinvested: bool = False
    journal_entry_id: UUID | None = None


class RealizedLotResponse(BaseModel):
    lot_id: UUID
    acquired_date: date | None = None
    sold_date: date
    quantity: Quantity
    basis: MoneyAmount
    proceeds: MoneyAmount
    gain_loss: MoneyAmount
    holding_period: int | None = None
    currency: CurrencyCode


class CostBasisMethodUpdateRequest(BaseModel):
    cost_basis_method: CostBasisMethod


class BrokerageImportRequest(BaseModel):
    statement_id: UUID | None = None
    payload: dict | None = None
    filename: str | None = None
    source_document_id: str | None = None

    @field_validator("payload")
    @classmethod
    def _payload_carries_no_floats(cls, value: dict | None) -> dict | None:
        if value is not None:
            reject_json_floats(value, "payload")
        return value

    @model_validator(mode="after")
    def _require_statement_or_payload(self) -> "BrokerageImportRequest":
        if (self.statement_id is None) == (self.payload is None):
            raise ValueError("Provide either statement_id or payload, not both")
        return self


class BrokerageImportResponse(BaseModel):
    broker: str
    parsed_positions: NonNegInt
    created_atomic_positions: NonNegInt
    existing_atomic_positions: NonNegInt
    reconcile_created: NonNegInt
    reconcile_updated: NonNegInt
    reconcile_disposed: NonNegInt
    skipped: NonNegInt
    account_id: UUID | None = None


class AllocationBreakdownResponse(BaseModel):
    category: str
    value: Decimal = Field(decimal_places=2, description="Allocated monetary value for the category.")
    percentage: Decimal = Field(decimal_places=2, description="Share of total portfolio value as a percentage.")
    count: int


class DividendCreateRequest(BaseModel):
    payment_date: date
    amount: Decimal = Field(decimal_places=2, gt=0, description="Gross dividend payout amount.")
    currency: str = Field(min_length=3, max_length=3, description="ISO 4217 dividend currency code.")
    dividend_type: str = "ordinary"
    notes: str | None = None
    cash_account_id: UUID | None = None
    dividend_income_account_id: UUID | None = None
    withholding_tax: Decimal = Field(
        default=Decimal("0.00"),
        decimal_places=2,
        ge=0,
        description="Tax withheld at source in the dividend currency.",
    )
    withholding_tax_account_id: UUID | None = None


class TradeCreateRequest(BaseModel):
    side: Literal["BUY", "SELL"]
    transaction_date: date
    asset_identifier: str = Field(min_length=1, max_length=32)
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    currency: CurrencyCode
    fees: Decimal = Field(default=Decimal("0.00"), ge=0)
    cost_basis_method: CostBasisMethod = CostBasisMethod.FIFO
    cash_account_id: UUID | None = None
    investment_account_id: UUID | None = None
    realized_pnl_account_id: UUID | None = None


class TradeRecordResponse(BaseModel):
    transaction_id: UUID
    position_id: UUID
    journal_entry_id: UUID
    side: Literal["BUY", "SELL"]
    asset_identifier: str
    quantity: Quantity
    unit_price: Decimal
    gross_amount: MoneyAmount
    fees: MoneyAmount
    cost_basis: MoneyAmount
    realized_pnl: MoneyAmount
    currency: CurrencyCode
    position_quantity: Quantity
    position_cost_basis: MoneyAmount | None = None


__all__ = [
    "AllocationBreakdownResponse",
    "BrokerageImportRequest",
    "BrokerageImportResponse",
    "CostBasisMethod",
    "CostBasisMethodUpdateRequest",
    "CostBasisMethodUpdateResponse",
    "DividendCreateRequest",
    "DividendEventResponse",
    "HoldingResponse",
    "HoldingsListResponse",
    "InvestmentPerformanceAllocationRow",
    "InvestmentPerformanceDataFreshness",
    "InvestmentPerformanceHoldingRow",
    "InvestmentPerformanceMarketValuationSelection",
    "InvestmentPerformanceReportScheduleResponse",
    "NonNegInt",
    "OptionalRate",
    "PortfolioSummaryDashboardResponse",
    "PortfolioSummaryResponse",
    "PortfolioVerificationState",
    "PositionStatus",
    "RealizedLotResponse",
    "TradeCreateRequest",
    "TradeRecordResponse",
]
