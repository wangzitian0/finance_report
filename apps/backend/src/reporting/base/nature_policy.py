"""Where each account nature goes under each reporting standard (#3508).

Code alone maps a nature to its report lines and cash-flow activity, so no model
is called while a report is built. Every ``(nature, standard)`` pair is present.
An account without a nature has no placement; its caller decides what to show.

The framework balance sheet and income statement, the cash-flow statement and readiness read this module.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from src.extraction import AssetType
from src.ledger import AccountNature, AccountType
from src.pricing import ManualValuationComponentType
from src.reporting.base.cash_flow_types import CashActivity
from src.reporting.base.types import PersonalReportingFrameworkId, ReportLineId


@dataclass(frozen=True, slots=True)
class NaturePlacement:
    """The presentation of one nature under one reporting standard."""

    balance_sheet_line: ReportLineId | None
    """Set for asset, liability and equity natures."""

    income_statement_line: ReportLineId | None
    """Set for income and expense natures that have no transaction category.

    ``None`` for operating income and expense, where the category decides the line.
    ``FX_LOSS`` is an expense that shares the FX gain/loss line of the income
    section, so whoever fills that line must subtract its amount.
    """

    cash_flow_activity: CashActivity | None
    """Activity of the cash that moves against a line of this nature.

    ``None`` for cash itself and for lines that only state a balance.
    """

    is_cash: bool


@dataclass(frozen=True, slots=True)
class _StandardChoices:
    """Everything that differs between the standards."""

    listed_security_line: ReportLineId
    investment_property_line: ReportLineId
    interest_and_dividend_received: CashActivity
    interest_paid: CashActivity


_STANDARDS: Mapping[PersonalReportingFrameworkId, _StandardChoices] = {
    PersonalReportingFrameworkId.US_GAAP_LIKE: _StandardChoices(
        listed_security_line=ReportLineId.MARKETABLE_SECURITIES,
        investment_property_line=ReportLineId.MANUAL_PRIVATE_ASSETS,
        interest_and_dividend_received="Operating",
        interest_paid="Operating",
    ),
    PersonalReportingFrameworkId.HKFRS_LIKE: _StandardChoices(
        listed_security_line=ReportLineId.FINANCIAL_ASSETS_AT_FAIR_VALUE,
        investment_property_line=ReportLineId.INVESTMENT_PROPERTY,
        interest_and_dividend_received="Investing",
        interest_paid="Financing",
    ),
}


def _on_balance_sheet(line: ReportLineId, activity: CashActivity | None, *, is_cash: bool = False) -> NaturePlacement:
    return NaturePlacement(line, None, activity, is_cash)


def _on_income_statement(line: ReportLineId | None, activity: CashActivity) -> NaturePlacement:
    return NaturePlacement(None, line, activity, False)


def _placements(standard: _StandardChoices) -> dict[AccountNature, NaturePlacement]:
    private = ReportLineId.MANUAL_PRIVATE_ASSETS
    debt = ReportLineId.FINANCIAL_LIABILITIES
    received = standard.interest_and_dividend_received
    return {
        AccountNature.CASH: _on_balance_sheet(ReportLineId.CASH_AND_CASH_EQUIVALENTS, None, is_cash=True),
        AccountNature.CASH_IN_TRANSIT: _on_balance_sheet(ReportLineId.CASH_IN_TRANSIT, None, is_cash=True),
        AccountNature.LISTED_SECURITY: _on_balance_sheet(standard.listed_security_line, "Investing"),
        AccountNature.FUND: _on_balance_sheet(ReportLineId.INVESTMENTS_FUNDS, "Investing"),
        AccountNature.RESTRICTED_COMPENSATION: _on_balance_sheet(ReportLineId.RESTRICTED_COMPENSATION, "Investing"),
        AccountNature.PROPERTY: _on_balance_sheet(private, "Investing"),
        AccountNature.INVESTMENT_PROPERTY: _on_balance_sheet(standard.investment_property_line, "Investing"),
        AccountNature.RETIREMENT_AND_INSURANCE: _on_balance_sheet(private, "Investing"),
        AccountNature.RECEIVABLE: _on_balance_sheet(private, "Investing"),
        AccountNature.OTHER_ASSET: _on_balance_sheet(private, "Investing"),
        AccountNature.TAX_RECEIVABLE: _on_balance_sheet(private, "Operating"),
        AccountNature.CREDIT_CARD: _on_balance_sheet(debt, "Financing"),
        AccountNature.LOAN: _on_balance_sheet(debt, "Financing"),
        AccountNature.MORTGAGE: _on_balance_sheet(debt, "Financing"),
        AccountNature.TAX_PAYABLE: _on_balance_sheet(debt, "Operating"),
        AccountNature.OTHER_LIABILITY: _on_balance_sheet(debt, "Financing"),
        AccountNature.OPENING_BALANCE: _on_balance_sheet(ReportLineId.OPENING_BALANCES, None),
        AccountNature.UNEXPLAINED_GAP: _on_balance_sheet(ReportLineId.UNEXPLAINED_BALANCE_DIFFERENCES, None),
        AccountNature.OWNER_EQUITY: _on_balance_sheet(ReportLineId.OWNER_EQUITY, "Financing"),
        AccountNature.VALUATION_RESERVE: _on_balance_sheet(ReportLineId.VALUATION_RESERVE, None),
        AccountNature.OPERATING_INCOME: _on_income_statement(None, "Operating"),
        AccountNature.INTEREST_INCOME: _on_income_statement(ReportLineId.DIVIDENDS_AND_INTEREST, received),
        AccountNature.DIVIDEND_INCOME: _on_income_statement(ReportLineId.DIVIDENDS_AND_INTEREST, received),
        AccountNature.INVESTMENT_GAIN: _on_income_statement(ReportLineId.INVESTMENT_INCOME, "Investing"),
        AccountNature.FX_GAIN: _on_income_statement(ReportLineId.FX_GAIN_LOSS, "Operating"),
        AccountNature.OPERATING_EXPENSE: _on_income_statement(None, "Operating"),
        AccountNature.INTEREST_EXPENSE: _on_income_statement(ReportLineId.OTHER_EXPENSES, standard.interest_paid),
        AccountNature.INVESTMENT_FEE: _on_income_statement(ReportLineId.INVESTMENT_FEES, "Investing"),
        AccountNature.WITHHOLDING_TAX: _on_income_statement(ReportLineId.OTHER_EXPENSES, "Operating"),
        AccountNature.INVESTMENT_LOSS: _on_income_statement(ReportLineId.OTHER_EXPENSES, "Investing"),
        AccountNature.FX_LOSS: _on_income_statement(ReportLineId.FX_GAIN_LOSS, "Operating"),
    }


NATURE_PLACEMENTS: Mapping[tuple[AccountNature, PersonalReportingFrameworkId], NaturePlacement] = MappingProxyType(
    {
        (nature, framework_id): placement
        for framework_id, standard in _STANDARDS.items()
        for nature, placement in _placements(standard).items()
    }
)

#: The nature that a manual valuation of each component type holds.
NATURE_BY_COMPONENT_TYPE: Mapping[ManualValuationComponentType, AccountNature] = MappingProxyType(
    {
        ManualValuationComponentType.PROPERTY_VALUE: AccountNature.PROPERTY,
        ManualValuationComponentType.MORTGAGE_BALANCE: AccountNature.MORTGAGE,
        ManualValuationComponentType.CPF_BALANCE: AccountNature.RETIREMENT_AND_INSURANCE,
        ManualValuationComponentType.LONG_TERM_SAVINGS: AccountNature.RETIREMENT_AND_INSURANCE,
        ManualValuationComponentType.TAX_PAYABLE: AccountNature.TAX_PAYABLE,
        ManualValuationComponentType.TAX_REFUND: AccountNature.TAX_RECEIVABLE,
        ManualValuationComponentType.INSURANCE_CASH_VALUE: AccountNature.RETIREMENT_AND_INSURANCE,
        ManualValuationComponentType.ESOP: AccountNature.RESTRICTED_COMPENSATION,
        ManualValuationComponentType.RSU: AccountNature.RESTRICTED_COMPENSATION,
        ManualValuationComponentType.STOCK_OPTIONS: AccountNature.RESTRICTED_COMPENSATION,
        ManualValuationComponentType.OTHER_ASSET: AccountNature.OTHER_ASSET,
        ManualValuationComponentType.OTHER_LIABILITY: AccountNature.OTHER_LIABILITY,
        ManualValuationComponentType.RETIREMENT_ACCOUNT: AccountNature.RETIREMENT_AND_INSURANCE,
        ManualValuationComponentType.SOCIAL_SECURITY_PERSONAL_ACCOUNT: AccountNature.RETIREMENT_AND_INSURANCE,
        ManualValuationComponentType.LONG_TERM_BENEFIT_ASSET: AccountNature.RETIREMENT_AND_INSURANCE,
    }
)


def holding_intent_of(notes: str | None) -> str | None:
    """The ``holding_intent:`` value of a manual valuation note, in lower case."""
    match = re.search(r"holding_intent:\s*(\w+)", notes or "", re.IGNORECASE)
    return match.group(1).lower() if match else None


def nature_of_manual_valuation(
    component_type: ManualValuationComponentType, holding_intent: str | None
) -> AccountNature:
    """The nature of one manual valuation. A property that is held as an investment is investment property."""
    if component_type is ManualValuationComponentType.PROPERTY_VALUE and holding_intent == "investment":
        return AccountNature.INVESTMENT_PROPERTY
    return NATURE_BY_COMPONENT_TYPE[component_type]


_LINE_NATURE_OF_UNCLASSIFIED: Mapping[AccountType, AccountNature] = MappingProxyType(
    {
        AccountType.ASSET: AccountNature.CASH,
        AccountType.LIABILITY: AccountNature.OTHER_LIABILITY,
        AccountType.EQUITY: AccountNature.OWNER_EQUITY,
    }
)


def unclassified_balance_sheet_line(
    account_type: AccountType, framework_id: PersonalReportingFrameworkId, *, holds_securities: bool
) -> ReportLineId | None:
    """The line of an account that nobody has classified, by its type alone.

    ``holds_securities`` is true for an asset account whose code states that it holds securities. ``None``
    for income and expense, which are not on the balance sheet. This chooses a line only: it gives the
    account no nature, so readiness still names it and no account counts as cash because of it.
    """
    nature = AccountNature.LISTED_SECURITY if holds_securities else _LINE_NATURE_OF_UNCLASSIFIED.get(account_type)
    return NATURE_PLACEMENTS[(nature, framework_id)].balance_sheet_line if nature is not None else None


#: The net worth allocation class of an asset account of each nature. Any other asset, or no nature, is "other".
ALLOCATION_CLASS_BY_NATURE: Mapping[AccountNature, str] = MappingProxyType(
    {
        AccountNature.CASH: "cash",
        AccountNature.CASH_IN_TRANSIT: "cash",
        AccountNature.LISTED_SECURITY: "public_equity",
        AccountNature.FUND: "public_equity",
        AccountNature.RESTRICTED_COMPENSATION: "restricted_comp",
        AccountNature.PROPERTY: "real_estate",
        AccountNature.INVESTMENT_PROPERTY: "real_estate",
        AccountNature.RETIREMENT_AND_INSURANCE: "retirement_and_benefit_assets",
    }
)

#: The nature of a holding of each asset type. A holding without an asset type has none.
NATURE_BY_ASSET_TYPE: Mapping[AssetType, AccountNature] = MappingProxyType(
    {
        AssetType.STOCK: AccountNature.LISTED_SECURITY,
        AssetType.ETF: AccountNature.LISTED_SECURITY,
        AssetType.BOND: AccountNature.LISTED_SECURITY,
        AssetType.MUTUAL_FUND: AccountNature.FUND,
        AssetType.CASH: AccountNature.CASH,
        AssetType.PROPERTY: AccountNature.PROPERTY,
        AssetType.OTHER: AccountNature.OTHER_ASSET,
    }
)

__all__ = [
    "ALLOCATION_CLASS_BY_NATURE",
    "NATURE_BY_ASSET_TYPE",
    "NATURE_BY_COMPONENT_TYPE",
    "NATURE_PLACEMENTS",
    "NaturePlacement",
    "holding_intent_of",
    "nature_of_manual_valuation",
    "unclassified_balance_sheet_line",
]
