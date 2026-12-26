"""Reporting domain value objects, policy models, and personal report package types."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, model_serializer, model_validator

from src.audit import DataProvenance
from src.book import OpenPoint
from src.ledger import AccountType
from src.platform import CurrencyCode, default_list, default_obj, validate_internal_action_href
from src.portfolio import InvestmentPerformanceReportScheduleResponse
from src.reporting.base.cash_flow_types import CashFlowPreview, CashFlowResponse
from src.reporting.base.frozen_policy_types import FrameworkPolicyResult
from src.reporting.base.types import PersonalReportingFrameworkId, ReportLineId

ActionHref = Annotated[str, AfterValidator(validate_internal_action_href)]
CurrencyStr = Annotated[str, Field(min_length=3, max_length=3)]
NonNegInt = Annotated[int, Field(ge=0)]
PosInt = Annotated[int, Field(ge=1)]
_omit_none = lambda v: v is None  # noqa: E731


class ReportLine(BaseModel):
    line_id: ReportLineId | None = Field(default=None, exclude_if=_omit_none, description="Framework line id.")
    account_id: UUID
    name: str
    type: AccountType
    parent_id: UUID | None = None
    amount: Decimal
    provenance: DataProvenance | None = None
    source_currency: CurrencyStr | None = Field(default=None, exclude_if=_omit_none, description="Native currency.")
    native_amount: Decimal | None = Field(default=None, exclude_if=_omit_none, description="Signed native balance.")
    allocation_source_type: (
        Literal[
            "ledger_account",
            "manual_valuation",
            "portfolio_market_adjustment",
            "portfolio_cost_basis",
            "internal_transfer_fee",
        ]
        | None
    ) = Field(default=None, exclude_if=_omit_none, description="Report line origin.")


class ExcludedHoldingRow(BaseModel):
    asset_class: str
    total_assets: Decimal | None
    total_liabilities: Decimal | None
    net_worth: Decimal | None
    warnings: list[dict[str, str]] = default_list()


class BalanceSheetResponse(BaseModel):
    as_of_date: date
    currency: CurrencyStr
    assets: list[ReportLine]
    liabilities: list[ReportLine]
    equity: list[ReportLine]
    total_assets: Decimal
    total_liabilities: Decimal
    total_equity: Decimal
    net_income: Decimal = Decimal("0.00")
    unrealized_fx_gain_loss: Decimal = Decimal("0.00")
    net_worth_adjustment_gain_loss: Decimal = Decimal("0.00")
    cta_adjustment: Decimal = Decimal("0.00")
    fx_warnings: list[dict[str, str]] = default_list()
    portfolio_warnings: list[dict[str, str]] = default_list()
    opening_balance_warnings: list[dict[str, str]] | None = Field(
        default=None, exclude_if=_omit_none, description="Only in a package stored before this warning was removed."
    )
    excluded_holdings: list[ExcludedHoldingRow] = default_list()
    equation_delta: Decimal
    is_balanced: bool


class IncomeStatementTrend(BaseModel):
    period_start: date
    period_end: date
    total_income: Decimal
    total_expenses: Decimal
    net_income: Decimal


class IncomeStatementResponse(BaseModel):
    start_date: date
    end_date: date
    currency: CurrencyStr
    income: list[ReportLine]
    expenses: list[ReportLine]
    total_income: Decimal
    total_expenses: Decimal
    net_income: Decimal
    fx_warnings: list[dict[str, str]] = default_list()
    trends: list[IncomeStatementTrend]


class PersonalReportPackageSectionContract(BaseModel):
    section_id: str
    label: str
    owner_domain: str
    period_type: str
    status: str
    required: bool = True
    blocking_issue: str | None = None
    decimal_total_fields: list[str] = default_list()


class PersonalReportPackageExportContract(BaseModel):
    formats: list[str]
    csv_columns: list[str]


class PersonalReportPackageContractResponse(BaseModel):
    package_id: str
    version: str
    period_semantics: dict[str, str]
    supported_frameworks: list[str] = default_list()
    selected_framework_id: str | None = None
    sections: list[PersonalReportPackageSectionContract]
    export_contract: PersonalReportPackageExportContract


class PersonalReportPackageReadinessBlocker(BaseModel):
    code: str
    label: str
    severity: str
    count: int
    reason: str
    action_href: ActionHref


class PersonalReportPackageReadinessState(str, Enum):
    DRAFT = "draft"
    BLOCKED = "blocked"
    READY = "ready"


class PersonalReportPackageSnapshotStatus(str, Enum):
    DRAFT = "draft"
    TRUSTED = "trusted"
    LEGACY_UNPROVEN = "legacy_unproven"


class PersonalReportPackageDocumentLifecycle(str, Enum):
    PREVIEW = "preview"
    FROZEN = "frozen"


class PersonalReportPackageInputCoverage(BaseModel):
    manifest_decision_count: NonNegInt = 0
    authoritative_input_count: NonNegInt = 0
    unproven_input_count: NonNegInt = 0


class PersonalReportPackageReadinessResponse(BaseModel):
    package_id: str
    state: PersonalReportPackageReadinessState
    label: str
    action_href: ActionHref
    blocking_count: int
    blockers: list[PersonalReportPackageReadinessBlocker] = Field(
        default_factory=list, description="Figures that contradict each other. Only these block."
    )
    open_points: list[OpenPoint] = Field(
        default_factory=list,
        exclude_if=lambda points: not points,
        description="What is open up to the report date. It does not block. Absent when nothing is open.",
    )
    input_coverage: PersonalReportPackageInputCoverage = default_obj(PersonalReportPackageInputCoverage)


class PersonalReportPackageSnapshotSummary(BaseModel):
    id: UUID
    package_id: str
    status: PersonalReportPackageSnapshotStatus
    framework_id: PersonalReportingFrameworkId
    start_date: date
    end_date: date
    as_of_date: date
    currency: CurrencyStr
    readiness_state: str
    is_latest: bool
    created_at: datetime | None = None


class PersonalReportPackageNote(BaseModel):
    note_id: str
    label: str
    owner_domain: str
    basis: str
    source_state: str
    applies_to_sections: list[str]
    disclosure: str


class PersonalReportPackageNotesResponse(BaseModel):
    section_id: str
    label: str
    status: str
    notes: list[PersonalReportPackageNote]
    non_compliance_statement: str


class PersonalReportPackageTraceabilityAnchor(BaseModel):
    state: str
    source_types: list[str] = default_list()
    entry_statuses: list[str] = default_list()
    identifier_fields: list[str] = default_list()
    identifiers: list[str] = default_list()
    unavailable_reason: str | None = None
    details: list[dict[str, str | Decimal | None]] = default_list()


class PersonalReportPackageTraceabilityLine(BaseModel):
    line_id: str
    section_id: str
    label: str
    amount_field: str | None = None
    currency_field: str | None = None
    source_state: str
    source_anchor: PersonalReportPackageTraceabilityAnchor
    ledger_anchor: PersonalReportPackageTraceabilityAnchor
    anchor_count: int = 0
    blocker_codes: list[str] = default_list()


class PersonalReportPackageCompletenessWarning(BaseModel):
    code: str
    label: str
    applies_to_sections: list[str]
    state: str
    remediation: str | None = None


class PersonalReportPackageTraceabilityResponse(BaseModel):
    section_id: str
    label: str
    status: str
    lines: list[PersonalReportPackageTraceabilityLine]
    completeness_warnings: list[PersonalReportPackageCompletenessWarning]


class PersonalReportPackageTraceabilityAnchorName(str, Enum):
    SOURCE = "source_anchor"
    LEDGER = "ledger_anchor"


class PersonalReportPackageTraceabilityAnchorSummary(BaseModel):
    state: str
    source_types: list[str] = default_list()
    entry_statuses: list[str] = default_list()
    identifier_fields: list[str] = default_list()
    unavailable_reason: str | None = None
    detail_count: NonNegInt


class PersonalReportPackageTraceabilityLineSummary(BaseModel):
    line_id: str
    section_id: str
    label: str
    amount_field: str | None = None
    currency_field: str | None = None
    source_state: str
    source_anchor: PersonalReportPackageTraceabilityAnchorSummary
    ledger_anchor: PersonalReportPackageTraceabilityAnchorSummary
    anchor_count: int = 0
    blocker_codes: list[str] = default_list()


class PersonalReportPackageTraceabilitySummaryResponse(BaseModel):
    section_id: str
    label: str
    status: str
    lines: list[PersonalReportPackageTraceabilityLineSummary]
    completeness_warnings: list[PersonalReportPackageCompletenessWarning]


class AnnualizedIncomeScheduleIncome(BaseModel):
    annualized_salary: Decimal
    annualized_bonus: Decimal
    annualized_dividend: Decimal
    annualized_total: Decimal
    currency: CurrencyStr
    calculation_basis: str


class AnnualizedIncomeScheduleHolding(BaseModel):
    ticker: str
    compensation_type: str
    fair_value: Decimal
    currency: CurrencyStr
    valuation_basis: str
    vesting_schedule: str | None = None
    unlock_date: date | None = None
    liquidity_class: str
    net_worth_treatment: str


class AnnualizedIncomeScheduleNetWorthTreatment(BaseModel):
    liquid_net_worth_default: str
    restricted_wealth_basis: str
    include_restricted_query: str
    exclude_restricted_query: str


class AnnualizedIncomeScheduleResponse(BaseModel):
    section_id: str
    label: str
    as_of_date: date
    trailing_period_start: date
    trailing_period_end: date
    trailing_period_days: int
    income: AnnualizedIncomeScheduleIncome
    restricted_holdings: list[AnnualizedIncomeScheduleHolding]
    restricted_fair_value_total: Decimal
    restricted_fair_value_total_currency: CurrencyStr
    restricted_fair_value_total_excludes: list[dict[str, str]] = Field(
        default_factory=list, exclude_if=lambda v: not v, description="Unconverted restricted holdings."
    )
    net_worth_treatment: AnnualizedIncomeScheduleNetWorthTreatment
    notes: list[str]


class PersonalReportPackageContext(BaseModel):
    framework_id: PersonalReportingFrameworkId
    start_date: date
    end_date: date
    as_of_date: date
    currency: CurrencyCode
    include_restricted: bool | None = Field(default=None, exclude_if=_omit_none, description="Restricted scope.")


class PersonalReportPackageStatementDispositionPolicy(BaseModel):
    schema_version: Literal["1"]
    policy_version: str
    mode: Literal["off", "observe", "enforce"]
    machine_confidence_threshold: Decimal
    pnl_effect_confidence_threshold: Decimal
    unknown_intent_outcome: Literal["review"]
    ambiguous_intent_outcome: Literal["review"]
    live_llm_proposals_enabled: bool
    deployment_git_sha: str
    semantic_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PersonalReportPackageTraceManifestEntry(BaseModel):
    decision_id: UUID
    input_refs: Annotated[list[str], Field(min_length=1)]
    target_kind: str
    target_id: str
    target_version: str
    assertion_kind: str
    assertion_id: str
    assertion_version: str
    authority_tier: str


class PersonalReportPackageSections(BaseModel):
    model_config = {"extra": "forbid"}

    balance_sheet: BalanceSheetResponse
    income_statement: IncomeStatementResponse
    cash_flow: CashFlowResponse
    investment_performance: InvestmentPerformanceReportScheduleResponse
    annualized_income_long_term: AnnualizedIncomeScheduleResponse
    notes: PersonalReportPackageNotesResponse
    traceability_appendix: PersonalReportPackageTraceabilityResponse

    @model_serializer(mode="wrap")
    def _serialize_sections(self, handler):
        data = handler(self)
        if (
            "excluded_holdings" not in self.balance_sheet.model_fields_set
            and not self.balance_sheet.excluded_holdings
            and isinstance(data.get("balance_sheet"), dict)
        ):
            data["balance_sheet"].pop("excluded_holdings", None)
        return data


class PersonalReportPackageDocumentBase(BaseModel):
    """The fields that every readable package document has."""

    model_config = {"extra": "forbid"}

    lifecycle: PersonalReportPackageDocumentLifecycle
    snapshot_id: UUID | None = None
    # A package that was frozen before names a decision and lists its inputs. A new one does not.
    package_decision_id: UUID | None = None
    generated_at: datetime
    frozen_at: datetime | None = None
    package_id: str
    status: PersonalReportPackageSnapshotStatus
    context: PersonalReportPackageContext
    contract: PersonalReportPackageContractResponse
    readiness: PersonalReportPackageReadinessResponse
    statement_disposition_policy: PersonalReportPackageStatementDispositionPolicy | None = None
    input_manifest: list[PersonalReportPackageTraceManifestEntry] = Field(default_factory=list)
    sections: PersonalReportPackageSections

    @model_validator(mode="after")
    def validate_trusted_is_frozen(self) -> PersonalReportPackageDocumentBase:
        if self.status is PersonalReportPackageSnapshotStatus.TRUSTED:
            if self.lifecycle is not PersonalReportPackageDocumentLifecycle.FROZEN:
                raise ValueError("only a frozen package document can be trusted")
            if self.snapshot_id is None:
                raise ValueError("a trusted package requires a snapshot id")
        return self


class PersonalReportPackageDocument(PersonalReportPackageDocumentBase):
    """The document that the package assembler writes."""

    schema_version: Literal["3"]


class PersonalReportPackageDocumentV2(PersonalReportPackageDocumentBase):
    """A frozen document from before #3508. Read and exported, never written."""

    schema_version: Literal["2"]
    framework_policy: FrameworkPolicyResult


StoredPackageDocument = Annotated[
    PersonalReportPackageDocument | PersonalReportPackageDocumentV2, Field(discriminator="schema_version")
]


class PersonalReportPackagePreviewSections(BaseModel):
    model_config = {"extra": "forbid"}

    balance_sheet: BalanceSheetResponse
    income_statement: IncomeStatementResponse
    cash_flow: CashFlowPreview
    investment_performance: InvestmentPerformanceReportScheduleResponse
    annualized_income_long_term: AnnualizedIncomeScheduleResponse
    notes: PersonalReportPackageNotesResponse
    traceability_appendix: PersonalReportPackageTraceabilitySummaryResponse


class PersonalReportPackagePreview(BaseModel):
    model_config = {"extra": "forbid"}

    schema_version: Literal["3"]
    lifecycle: Literal[PersonalReportPackageDocumentLifecycle.PREVIEW]
    generated_at: datetime
    package_id: str
    status: Literal[PersonalReportPackageSnapshotStatus.DRAFT]
    context: PersonalReportPackageContext
    contract: PersonalReportPackageContractResponse
    readiness: PersonalReportPackageReadinessResponse
    statement_disposition_policy: PersonalReportPackageStatementDispositionPolicy | None = None
    sections: PersonalReportPackagePreviewSections


class PersonalReportPackageSnapshotResponse(PersonalReportPackageSnapshotSummary):
    document: StoredPackageDocument


__all__ = [
    "ActionHref",
    "AnnualizedIncomeScheduleHolding",
    "AnnualizedIncomeScheduleIncome",
    "AnnualizedIncomeScheduleNetWorthTreatment",
    "AnnualizedIncomeScheduleResponse",
    "BalanceSheetResponse",
    "CurrencyStr",
    "ExcludedHoldingRow",
    "IncomeStatementResponse",
    "IncomeStatementTrend",
    "NonNegInt",
    "PersonalReportPackageCompletenessWarning",
    "PersonalReportPackageContext",
    "PersonalReportPackageContractResponse",
    "PersonalReportPackageDocument",
    "PersonalReportPackageDocumentLifecycle",
    "PersonalReportPackageDocumentV2",
    "PersonalReportPackageExportContract",
    "PersonalReportPackageInputCoverage",
    "PersonalReportPackageNote",
    "PersonalReportPackageNotesResponse",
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
    "PosInt",
    "ReportLine",
    "StoredPackageDocument",
]
