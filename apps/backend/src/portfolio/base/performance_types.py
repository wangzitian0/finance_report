"""Portfolio holdings and investment-performance value objects."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from src.audit import DataProvenance
from src.platform import (
    BaseResponse,
    CurrencyCode,
    MoneyAmount,
    Percent,
    Quantity,
    default_list,
)
from src.portfolio.base.position_lot_reconciler import PortfolioVerificationState
from src.portfolio.base.types import CostBasisMethod, PositionStatus

NonNegInt = Annotated[int, Field(ge=0)]
OptionalRate = Annotated[Decimal | None, Field(decimal_places=2)]


class HoldingResponse(BaseResponse):
    id: UUID
    user_id: UUID
    account_id: UUID
    asset_identifier: str
    quantity: Quantity
    # None: no purchase is recorded for the position, so cost and profit are unknown (#2920).
    cost_basis: MoneyAmount | None
    market_value: MoneyAmount
    unrealized_pnl: MoneyAmount | None
    unrealized_pnl_percent: Percent | None
    currency: CurrencyCode
    native_cost_basis: MoneyAmount | None
    native_currency: CurrencyCode
    acquisition_date: date
    disposal_date: date | None = None
    status: PositionStatus
    cost_basis_method: CostBasisMethod | None = None
    verification_state: PortfolioVerificationState = PortfolioVerificationState.SNAPSHOT_ONLY
    account_name: str | None = None
    asset_type: str | None = None
    sector: str | None = None
    geography: str | None = None
    provenance: DataProvenance | None = None


class PortfolioSummaryResponse(BaseModel):
    total_market_value: MoneyAmount
    # None when one or more active positions have no recorded purchase (#2920).
    total_cost_basis: MoneyAmount | None
    total_unrealized_pnl: MoneyAmount | None
    total_unrealized_pnl_percent: Percent | None
    total_realized_pnl: MoneyAmount
    total_realized_pnl_percent: Percent
    net_pnl: MoneyAmount | None
    net_pnl_percent: Percent | None
    positions_without_cost_count: int = 0
    holdings_count: int
    active_positions_count: int
    disposed_positions_count: int
    currency: CurrencyCode


class PortfolioSummaryDashboardResponse(PortfolioSummaryResponse):
    realized_pnl_ytd: MoneyAmount
    dividend_income_ytd: MoneyAmount


class InvestmentPerformanceHoldingRow(BaseModel):
    asset_identifier: str
    quantity: Quantity
    cost_basis: MoneyAmount | None
    market_value: MoneyAmount
    unrealized_pnl: MoneyAmount | None
    realized_pnl: MoneyAmount
    dividend_income: MoneyAmount
    currency: CurrencyCode


class InvestmentPerformanceMarketValuationSelection(BaseModel):
    asset_identifier: str
    observation_id: UUID
    requested_as_of: date


class InvestmentPerformanceAllocationRow(BaseModel):
    dimension: str
    category: str
    value: MoneyAmount
    percentage: Percent
    count: int


class InvestmentPerformanceDataFreshness(BaseModel):
    latest_price_date: date | None
    market_data_provider: str | None
    stale: bool
    stale_holdings: list[str] = default_list()
    manual_override_basis: str | None = None


class InvestmentPerformanceReportScheduleResponse(BaseModel):
    period_start: date
    period_end: date
    as_of_date: date
    currency: CurrencyCode
    xirr: OptionalRate
    time_weighted_return: OptionalRate
    money_weighted_return: OptionalRate
    realized_pnl: MoneyAmount
    unrealized_pnl: MoneyAmount | None
    dividend_income: MoneyAmount
    dividend_yield: OptionalRate
    holdings: list[InvestmentPerformanceHoldingRow]
    market_valuation_selections: list[InvestmentPerformanceMarketValuationSelection] = default_list()
    allocation: list[InvestmentPerformanceAllocationRow]
    data_freshness: InvestmentPerformanceDataFreshness
    source_links: list[str]
    notes: list[str]
