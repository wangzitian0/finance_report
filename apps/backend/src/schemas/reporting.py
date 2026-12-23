"""Pydantic transport schemas for financial reporting endpoints."""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from src.ledger import AccountType, Direction
from src.reporting import (
    AnnualizedIncomeScheduleHolding,
    AnnualizedIncomeScheduleIncome,
    AnnualizedIncomeScheduleNetWorthTreatment,
    AnnualizedIncomeScheduleResponse,
    BalanceSheetResponse,
    CashFlowPreview,
    CashFlowResponse,
    ExcludedHoldingRow,
    FrameworkPolicyDecision,
    FrameworkPolicyEvidenceAnchor,
    FrameworkPolicyFact,
    FrameworkPolicyGap,
    FrameworkPolicyMatrix,
    FrameworkPolicyMatrixRule,
    FrameworkPolicyPreview,
    FrameworkPolicyResult,
    IncomeStatementResponse,
    IncomeStatementTrend,
    InvariantStatus as InvariantStatus,
    MonthContinuityBucket as MonthContinuityBucket,
    PersonalDataQualityHealthResponse as PersonalDataQualityHealthResponse,
    PersonalReportingFrameworkId,
    PersonalReportPackageCompletenessWarning,
    PersonalReportPackageContext,
    PersonalReportPackageContractResponse,
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageExportContract,
    PersonalReportPackageInputCoverage,
    PersonalReportPackageNote,
    PersonalReportPackageNotesResponse,
    PersonalReportPackagePreview,
    PersonalReportPackagePreviewSections,
    PersonalReportPackageReadinessBlocker,
    PersonalReportPackageReadinessResponse,
    PersonalReportPackageReadinessState,
    PersonalReportPackageSectionContract,
    PersonalReportPackageSections,
    PersonalReportPackageSnapshotResponse,
    PersonalReportPackageSnapshotStatus,
    PersonalReportPackageSnapshotSummary,
    PersonalReportPackageStatementDispositionPolicy,
    PersonalReportPackageTraceabilityAnchor,
    PersonalReportPackageTraceabilityAnchorName,
    PersonalReportPackageTraceabilityAnchorSummary,
    PersonalReportPackageTraceabilityLine,
    PersonalReportPackageTraceabilityLineSummary,
    PersonalReportPackageTraceabilityResponse,
    PersonalReportPackageTraceabilitySummaryResponse,
    PersonalReportPackageTraceManifestEntry,
    PolicyDimension,
    PolicyFactDomain,
    PolicyProvenance,
    PolicyReviewState,
    QualityActionItem as QualityActionItem,
    QualityGrade as QualityGrade,
    ReportLine,
    ReportLineId,
)
from src.schemas.base import CurrencyCode, default_list, default_obj

CurrencyStr = Annotated[str, Field(min_length=3, max_length=3)]
NonNegInt = Annotated[int, Field(ge=0)]
PosInt = Annotated[int, Field(ge=1)]


class AccountLineageLine(BaseModel):
    journal_line_id: UUID
    journal_entry_id: UUID
    entry_date: date
    memo: str
    direction: Direction
    original_amount: Decimal
    original_currency: CurrencyStr
    amount: Decimal


class AccountLineageResponse(BaseModel):
    account_id: UUID
    account_name: str
    account_type: AccountType
    currency: CurrencyStr
    as_of_date: date
    start_date: date | None = None
    total: Decimal
    lines: list[AccountLineageLine]
    fx_warnings: list[dict[str, str]] = default_list()


class NetWorthGranularity(str, Enum):
    DAILY = "daily"
    MONTHLY = "monthly"


class NetWorthTimeSeriesPoint(BaseModel):
    date: date
    total_assets: Decimal
    total_liabilities: Decimal
    net_worth: Decimal
    currency: CurrencyStr
    incomplete: bool = default_obj(lambda: False)
    missing_fx_currencies: list[str] = default_list()


class NetWorthTimeSeriesResponse(BaseModel):
    currency: CurrencyStr
    granularity: NetWorthGranularity
    points: list[NetWorthTimeSeriesPoint]
    fx_warnings: list[dict[str, str]] = default_list()


class NetWorthAllocationSourceLine(BaseModel):
    source_type: str
    source_id: UUID | None = None
    label: str
    value: Decimal


class NetWorthAllocationRow(BaseModel):
    asset_class: str
    liquidity_class: str
    source_currency: CurrencyStr
    value: Decimal
    percentage_of_net_worth: Decimal | None = None
    source_line_count: NonNegInt
    source_lines: list[NetWorthAllocationSourceLine]


class NetWorthAllocationResponse(BaseModel):
    as_of_date: date
    currency: CurrencyStr
    include_restricted: bool
    total_assets: Decimal
    total_liabilities: Decimal
    net_worth: Decimal
    rows: list[NetWorthAllocationRow]
    opening_balance_warnings: list[dict[str, str]] = default_list()
    portfolio_warnings: list[dict[str, str]] = default_list()
    excluded_holdings: list[ExcludedHoldingRow] = default_list()


class ExportFormat(str, Enum):
    CSV = "csv"


class PackageSnapshotExportFormat(str, Enum):
    JSON = "json"
    CSV = "csv"
    ZIP = "zip"


class ExportReportType(str, Enum):
    BALANCE_SHEET = "balance-sheet"
    INCOME_STATEMENT = "income-statement"
    CASH_FLOW = "cash-flow"


class ReportCoverageResponse(BaseModel):
    as_of_date: date
    coverage_start: date | None = None
    earliest_start: date | None = None
    limiting_accounts: list[str] = default_list()
    latest_statement_end: date | None = None


class ReportingStandardResponse(BaseModel):
    """The standard that the caller's reports follow."""

    reporting_standard: PersonalReportingFrameworkId


class ReportingStandardUpdate(BaseModel):
    """Choose the standard that the caller's reports follow."""

    reporting_standard: PersonalReportingFrameworkId


class PersonalReportPackageGenerateRequest(BaseModel):
    framework_id: PersonalReportingFrameworkId | None = Field(
        default=None, description="Omit to use the reporting standard of the user settings."
    )
    start_date: date | None = None
    end_date: date | None = None
    as_of_date: date | None = None
    currency: CurrencyCode | None = None
    include_restricted: bool | None = None


class PersonalReportPackageLineDetailsPage(BaseModel):
    line_id: str
    anchor: PersonalReportPackageTraceabilityAnchorName
    total: NonNegInt
    limit: PosInt
    offset: NonNegInt
    details: list[dict[str, str | Decimal | None]] = default_list()


class PersonalReportPackageManifestEntriesPage(BaseModel):
    total: NonNegInt
    limit: PosInt
    offset: NonNegInt
    entries: list[PersonalReportPackageTraceManifestEntry] = default_list()


class PersonalReportPackagePolicyDecisionsPage(BaseModel):
    total: NonNegInt
    limit: PosInt
    offset: NonNegInt
    decisions: list[FrameworkPolicyDecision] = default_list()


__all__ = [
    "AccountLineageLine",
    "AccountLineageResponse",
    "AnnualizedIncomeScheduleHolding",
    "AnnualizedIncomeScheduleIncome",
    "AnnualizedIncomeScheduleNetWorthTreatment",
    "AnnualizedIncomeScheduleResponse",
    "BalanceSheetResponse",
    "CashFlowPreview",
    "CashFlowResponse",
    "ExcludedHoldingRow",
    "ExportFormat",
    "ExportReportType",
    "FrameworkPolicyDecision",
    "FrameworkPolicyEvidenceAnchor",
    "FrameworkPolicyFact",
    "FrameworkPolicyGap",
    "FrameworkPolicyMatrix",
    "FrameworkPolicyMatrixRule",
    "FrameworkPolicyPreview",
    "FrameworkPolicyResult",
    "IncomeStatementResponse",
    "IncomeStatementTrend",
    "InvariantStatus",
    "MonthContinuityBucket",
    "NetWorthAllocationResponse",
    "NetWorthAllocationRow",
    "NetWorthAllocationSourceLine",
    "NetWorthGranularity",
    "NetWorthTimeSeriesPoint",
    "NetWorthTimeSeriesResponse",
    "PackageSnapshotExportFormat",
    "PersonalDataQualityHealthResponse",
    "PersonalReportPackageCompletenessWarning",
    "PersonalReportPackageContext",
    "PersonalReportPackageContractResponse",
    "PersonalReportPackageDocument",
    "PersonalReportPackageDocumentLifecycle",
    "PersonalReportPackageExportContract",
    "PersonalReportPackageGenerateRequest",
    "PersonalReportPackageInputCoverage",
    "PersonalReportPackageLineDetailsPage",
    "PersonalReportPackageManifestEntriesPage",
    "PersonalReportPackageNote",
    "PersonalReportPackageNotesResponse",
    "PersonalReportPackagePolicyDecisionsPage",
    "PersonalReportPackagePreview",
    "PersonalReportPackagePreviewSections",
    "PersonalReportPackageReadinessBlocker",
    "PersonalReportPackageReadinessResponse",
    "PersonalReportPackageReadinessState",
    "PersonalReportPackageSectionContract",
    "PersonalReportPackageSections",
    "PersonalReportPackageSnapshotResponse",
    "PersonalReportPackageSnapshotStatus",
    "PersonalReportPackageSnapshotSummary",
    "PersonalReportPackageStatementDispositionPolicy",
    "PersonalReportPackageTraceManifestEntry",
    "PersonalReportPackageTraceabilityAnchor",
    "PersonalReportPackageTraceabilityAnchorName",
    "PersonalReportPackageTraceabilityAnchorSummary",
    "PersonalReportPackageTraceabilityLine",
    "PersonalReportPackageTraceabilityLineSummary",
    "PersonalReportPackageTraceabilityResponse",
    "PersonalReportPackageTraceabilitySummaryResponse",
    "PersonalReportingFrameworkId",
    "PolicyDimension",
    "PolicyFactDomain",
    "PolicyProvenance",
    "PolicyReviewState",
    "QualityActionItem",
    "QualityGrade",
    "ReportCoverageResponse",
    "ReportLine",
    "ReportLineId",
]
