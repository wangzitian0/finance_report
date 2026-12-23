"""#3508: where each account nature goes under each reporting standard."""

import pytest

from src.extraction import AssetType
from src.ledger import AccountNature, AccountType
from src.pricing import ManualValuationComponentType
from src.reporting.base.l1_registry import (
    get_framework_ordered_lines,
    get_registered_line,
    is_valid_line_for_framework,
)
from src.reporting.base.nature_policy import (
    NATURE_BY_ASSET_TYPE,
    NATURE_BY_COMPONENT_TYPE,
    NATURE_PLACEMENTS,
    NaturePlacement,
    unclassified_balance_sheet_line,
)
from src.reporting.base.types import PersonalReportingFrameworkId

pytestmark = pytest.mark.no_db

US = PersonalReportingFrameworkId.US_GAAP_LIKE
HK = PersonalReportingFrameworkId.HKFRS_LIKE

CASH_LINE = "assets.cash_and_cash_equivalents"
PRIVATE = "assets.manual_private_assets"
DEBT = "liabilities.financial_liabilities"
OP, INV, FIN = "Operating", "Investing", "Financing"

# nature: (balance-sheet line US, HK, income-statement line, cash-flow activity US, HK, is cash)
EXPECTED = {
    "CASH": (CASH_LINE, CASH_LINE, None, None, None, True),
    "CASH_IN_TRANSIT": ("assets.cash_in_transit", "assets.cash_in_transit", None, None, None, True),
    "LISTED_SECURITY": (
        "assets.marketable_securities",
        "assets.financial_assets_at_fair_value",
        None,
        INV,
        INV,
        False,
    ),
    "FUND": ("assets.investments.funds", "assets.investments.funds", None, INV, INV, False),
    "RESTRICTED_COMPENSATION": (
        "assets.restricted_compensation",
        "assets.restricted_compensation",
        None,
        INV,
        INV,
        False,
    ),
    "PROPERTY": (PRIVATE, PRIVATE, None, INV, INV, False),
    "INVESTMENT_PROPERTY": (PRIVATE, "assets.investment_property", None, INV, INV, False),
    "RETIREMENT_AND_INSURANCE": (PRIVATE, PRIVATE, None, INV, INV, False),
    "RECEIVABLE": (PRIVATE, PRIVATE, None, INV, INV, False),
    "OTHER_ASSET": (PRIVATE, PRIVATE, None, INV, INV, False),
    "TAX_RECEIVABLE": (PRIVATE, PRIVATE, None, OP, OP, False),
    "CREDIT_CARD": (DEBT, DEBT, None, FIN, FIN, False),
    "LOAN": (DEBT, DEBT, None, FIN, FIN, False),
    "MORTGAGE": (DEBT, DEBT, None, FIN, FIN, False),
    "TAX_PAYABLE": (DEBT, DEBT, None, OP, OP, False),
    "OTHER_LIABILITY": (DEBT, DEBT, None, FIN, FIN, False),
    "OPENING_BALANCE": ("equity.opening_balances", "equity.opening_balances", None, None, None, False),
    "UNEXPLAINED_GAP": (
        "equity.unexplained_balance_differences",
        "equity.unexplained_balance_differences",
        None,
        None,
        None,
        False,
    ),
    "OWNER_EQUITY": ("equity.owner_equity", "equity.owner_equity", None, FIN, FIN, False),
    "VALUATION_RESERVE": ("equity.valuation_reserve", "equity.valuation_reserve", None, None, None, False),
    "OPERATING_INCOME": (None, None, None, OP, OP, False),
    "INTEREST_INCOME": (None, None, "income.dividends_and_interest", OP, INV, False),
    "DIVIDEND_INCOME": (None, None, "income.dividends_and_interest", OP, INV, False),
    "INVESTMENT_GAIN": (None, None, "income.investment_income", INV, INV, False),
    "FX_GAIN": (None, None, "income.fx_gain_loss", OP, OP, False),
    "OPERATING_EXPENSE": (None, None, None, OP, OP, False),
    "INTEREST_EXPENSE": (None, None, "expenses.other", OP, FIN, False),
    "INVESTMENT_FEE": (None, None, "expenses.investment_fees", INV, INV, False),
    "WITHHOLDING_TAX": (None, None, "expenses.other", OP, OP, False),
    "INVESTMENT_LOSS": (None, None, "expenses.other", INV, INV, False),
    "FX_LOSS": (None, None, "income.fx_gain_loss", OP, OP, False),
}

EXPECTED_COMPONENTS = {
    "property_value": "PROPERTY",
    "mortgage_balance": "MORTGAGE",
    "cpf_balance": "RETIREMENT_AND_INSURANCE",
    "long_term_savings": "RETIREMENT_AND_INSURANCE",
    "tax_payable": "TAX_PAYABLE",
    "tax_refund": "TAX_RECEIVABLE",
    "insurance_cash_value": "RETIREMENT_AND_INSURANCE",
    "esop": "RESTRICTED_COMPENSATION",
    "rsu": "RESTRICTED_COMPENSATION",
    "stock_options": "RESTRICTED_COMPENSATION",
    "other_asset": "OTHER_ASSET",
    "other_liability": "OTHER_LIABILITY",
    "retirement_account": "RETIREMENT_AND_INSURANCE",
    "social_security_personal_account": "RETIREMENT_AND_INSURANCE",
    "long_term_benefit_asset": "RETIREMENT_AND_INSURANCE",
}

EXPECTED_ASSET_TYPES = {
    "stock": "LISTED_SECURITY",
    "etf": "LISTED_SECURITY",
    "bond": "LISTED_SECURITY",
    "mutual_fund": "FUND",
    "cash": "CASH",
    "property": "PROPERTY",
    "other": "OTHER_ASSET",
}


def _expected_placement(nature: str, framework: PersonalReportingFrameworkId) -> NaturePlacement:
    bs_us, bs_hk, income_line, activity_us, activity_hk, is_cash = EXPECTED[nature]
    return NaturePlacement(
        balance_sheet_line=bs_us if framework is US else bs_hk,
        income_statement_line=income_line,
        cash_flow_activity=activity_us if framework is US else activity_hk,
        is_cash=is_cash,
    )


def test_every_nature_and_standard_has_the_expected_placement() -> None:
    assert set(PersonalReportingFrameworkId) == {US, HK}, "add the new standard's column to EXPECTED"
    assert set(EXPECTED) == {nature.name for nature in AccountNature}
    assert set(NATURE_PLACEMENTS) == {(n, f) for n in AccountNature for f in PersonalReportingFrameworkId}
    for nature, framework in NATURE_PLACEMENTS:
        assert NATURE_PLACEMENTS[nature, framework] == _expected_placement(nature.name, framework), (nature, framework)


def test_placement_mapping_is_read_only() -> None:
    with pytest.raises(TypeError):
        NATURE_PLACEMENTS[AccountNature.CASH, US] = _expected_placement("LOAN", US)  # type: ignore[index]
    with pytest.raises(AttributeError):
        NATURE_PLACEMENTS[AccountNature.CASH, US].is_cash = False  # type: ignore[misc]


def test_every_placed_line_is_registered_for_its_statement_and_standard() -> None:
    sections = {"ASSET": "assets", "LIABILITY": "liabilities", "EQUITY": "equity"}
    kinds = {
        "CASH": "ASSET",
        "CREDIT_CARD": "LIABILITY",
        "OPENING_BALANCE": "EQUITY",
    }
    for (nature, framework), placement in NATURE_PLACEMENTS.items():
        for line_id, statement in (
            (placement.balance_sheet_line, "balance_sheet"),
            (placement.income_statement_line, "income_statement"),
        ):
            if line_id is None:
                continue
            registered = get_registered_line(line_id)
            assert registered is not None, (nature, framework, line_id)
            assert framework in registered.frameworks, (nature, framework, line_id)
            assert registered.statement == statement, (nature, framework, line_id)
    for name, kind in kinds.items():
        line = get_registered_line(NATURE_PLACEMENTS[AccountNature[name], US].balance_sheet_line)
        assert line is not None and line.section == sections[kind]


@pytest.mark.parametrize("framework", list(PersonalReportingFrameworkId))
def test_the_balance_sheet_lists_each_equity_line(framework: PersonalReportingFrameworkId) -> None:
    equity = [
        (line.line_id.value, line.label)
        for line in get_framework_ordered_lines(framework, "balance_sheet")
        if line.section == "equity"
    ]
    assert equity == [
        ("equity.opening_balances", "Opening balances"),
        ("equity.owner_equity", "Owner equity"),
        ("equity.unexplained_balance_differences", "Unexplained balance differences"),
        ("equity.valuation_reserve", "Valuation reserve"),
        ("equity.fx_translation", "FX translation adjustment"),
    ]


def test_every_manual_valuation_component_has_a_nature() -> None:
    assert set(NATURE_BY_COMPONENT_TYPE) == set(ManualValuationComponentType)
    assert {kind.value: nature.name for kind, nature in NATURE_BY_COMPONENT_TYPE.items()} == EXPECTED_COMPONENTS


def test_every_holding_asset_type_has_a_nature() -> None:
    assert set(NATURE_BY_ASSET_TYPE) == set(AssetType)
    assert {kind.value: nature.name for kind, nature in NATURE_BY_ASSET_TYPE.items()} == EXPECTED_ASSET_TYPES


@pytest.mark.parametrize("framework", list(PersonalReportingFrameworkId))
def test_every_instrument_and_component_maps_to_l1_line(framework: PersonalReportingFrameworkId) -> None:
    for kinds, natures in (
        (AssetType, NATURE_BY_ASSET_TYPE),
        (ManualValuationComponentType, NATURE_BY_COMPONENT_TYPE),
    ):
        for kind in kinds:
            line_id = NATURE_PLACEMENTS[natures[kind], framework].balance_sheet_line
            assert line_id is not None and is_valid_line_for_framework(line_id, framework), (framework, kind)


@pytest.mark.parametrize(
    ("framework", "securities"),
    [(US, "assets.marketable_securities"), (HK, "assets.financial_assets_at_fair_value")],
)
def test_an_unclassified_account_takes_the_line_of_its_type(
    framework: PersonalReportingFrameworkId, securities: str
) -> None:
    lines = {
        account_type.name: unclassified_balance_sheet_line(account_type, framework, holds_securities=False)
        for account_type in AccountType
    }
    assert lines == {
        "ASSET": CASH_LINE,
        "LIABILITY": DEBT,
        "EQUITY": "equity.owner_equity",
        "INCOME": None,
        "EXPENSE": None,
    }
    assert unclassified_balance_sheet_line(AccountType.ASSET, framework, holds_securities=True) == securities
