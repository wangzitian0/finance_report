"""``portfolio.base`` — the pure, self-contained core.

Ships the error hierarchy (plain ``Exception`` subclasses, no ORM
references). The package's aggregate/entities and their enums are
taxonomy-only in the contract (no ``module=``): ``ManagedPosition``/
``InvestmentLot``/``InvestmentTransaction``/``DividendIncome`` live in this
package's own ``orm/portfolio.py`` (#3123), while ``AtomicPosition`` lives in
``extraction``'s ``orm/layer2.py`` (extraction owns parsed statement facts;
portfolio owns managed positions).
"""

from __future__ import annotations

from src.portfolio.base.errors import (
    AssetNotFoundError,
    InsufficientDataError,
    InvestmentAccountingError,
    InvestmentAccountingValidationError,
    PerformanceError,
    PortfolioError,
    PortfolioNotFoundError,
    XIRRCalculationError,
)
from src.portfolio.base.performance_types import (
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
)
from src.portfolio.base.position_lot_reconciler import (
    PortfolioVerificationState,
    PositionLotReconciliationVerdict,
    reconcile_position_and_lots,
)
from src.portfolio.base.types import (
    CostBasisMethod,
    DividendEvent,
    DividendIncomeFact,
    PositionStatus,
    TradeAccounts,
    TradeOrder,
)

__all__ = [
    "AssetNotFoundError",
    "CostBasisMethod",
    "DividendEvent",
    "DividendIncomeFact",
    "HoldingResponse",
    "InsufficientDataError",
    "InvestmentAccountingError",
    "InvestmentAccountingValidationError",
    "InvestmentPerformanceAllocationRow",
    "InvestmentPerformanceDataFreshness",
    "InvestmentPerformanceHoldingRow",
    "InvestmentPerformanceMarketValuationSelection",
    "InvestmentPerformanceReportScheduleResponse",
    "NonNegInt",
    "OptionalRate",
    "PerformanceError",
    "PortfolioError",
    "PortfolioNotFoundError",
    "PortfolioSummaryDashboardResponse",
    "PortfolioSummaryResponse",
    "PortfolioVerificationState",
    "PositionLotReconciliationVerdict",
    "PositionStatus",
    "TradeAccounts",
    "TradeOrder",
    "XIRRCalculationError",
    "reconcile_position_and_lots",
]
