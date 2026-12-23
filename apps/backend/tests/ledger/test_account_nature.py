"""#3508: the base account vocabulary and the account type that each nature belongs to."""

import pytest

from src.ledger import ACCOUNT_TYPE_BY_NATURE, AccountNature, AccountType

pytestmark = pytest.mark.no_db

# Written out by hand: the value is what a later schema stores, the type is what the database will enforce.
EXPECTED = {
    "CASH": ("cash", "ASSET"),
    "CASH_IN_TRANSIT": ("cash_in_transit", "ASSET"),
    "LISTED_SECURITY": ("listed_security", "ASSET"),
    "FUND": ("fund", "ASSET"),
    "RESTRICTED_COMPENSATION": ("restricted_compensation", "ASSET"),
    "PROPERTY": ("property", "ASSET"),
    "INVESTMENT_PROPERTY": ("investment_property", "ASSET"),
    "RETIREMENT_AND_INSURANCE": ("retirement_and_insurance", "ASSET"),
    "RECEIVABLE": ("receivable", "ASSET"),
    "OTHER_ASSET": ("other_asset", "ASSET"),
    "TAX_RECEIVABLE": ("tax_receivable", "ASSET"),
    "CREDIT_CARD": ("credit_card", "LIABILITY"),
    "LOAN": ("loan", "LIABILITY"),
    "MORTGAGE": ("mortgage", "LIABILITY"),
    "TAX_PAYABLE": ("tax_payable", "LIABILITY"),
    "OTHER_LIABILITY": ("other_liability", "LIABILITY"),
    "OPENING_BALANCE": ("opening_balance", "EQUITY"),
    "UNEXPLAINED_GAP": ("unexplained_gap", "EQUITY"),
    "OWNER_EQUITY": ("owner_equity", "EQUITY"),
    "VALUATION_RESERVE": ("valuation_reserve", "EQUITY"),
    "OPERATING_INCOME": ("operating_income", "INCOME"),
    "INTEREST_INCOME": ("interest_income", "INCOME"),
    "DIVIDEND_INCOME": ("dividend_income", "INCOME"),
    "INVESTMENT_GAIN": ("investment_gain", "INCOME"),
    "FX_GAIN": ("fx_gain", "INCOME"),
    "OPERATING_EXPENSE": ("operating_expense", "EXPENSE"),
    "INTEREST_EXPENSE": ("interest_expense", "EXPENSE"),
    "INVESTMENT_FEE": ("investment_fee", "EXPENSE"),
    "WITHHOLDING_TAX": ("withholding_tax", "EXPENSE"),
    "INVESTMENT_LOSS": ("investment_loss", "EXPENSE"),
    "FX_LOSS": ("fx_loss", "EXPENSE"),
}


def test_the_vocabulary_has_exactly_these_members() -> None:
    assert {nature.name: nature.value for nature in AccountNature} == {
        name: value for name, (value, _) in EXPECTED.items()
    }
    assert all(isinstance(nature, str) for nature in AccountNature)


def test_every_nature_belongs_to_exactly_one_account_type() -> None:
    assert {nature.name: kind.value for nature, kind in ACCOUNT_TYPE_BY_NATURE.items()} == {
        name: kind for name, (_, kind) in EXPECTED.items()
    }
    assert set(ACCOUNT_TYPE_BY_NATURE.values()) == set(AccountType)


def test_the_type_mapping_is_read_only() -> None:
    with pytest.raises(TypeError):
        ACCOUNT_TYPE_BY_NATURE[AccountNature.CASH] = AccountType.LIABILITY  # type: ignore[index]
