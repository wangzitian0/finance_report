"""What an account is, independent of any reporting standard (#3508).

``AccountType`` says which side of the accounting equation an account is on. Its
nature says what it holds. An account whose nature nobody and nothing knows has
none (``None``); there is no "unknown" member.
"""

from __future__ import annotations

from collections.abc import Mapping
import enum
from types import MappingProxyType

from src.ledger.base.vocabulary import NON_CASH_ASSET_CODES, AccountType


class AccountNature(str, enum.Enum):
    """The base vocabulary that reports are derived from."""

    CASH = "cash"  # bank deposits and broker cash
    CASH_IN_TRANSIT = "cash_in_transit"
    LISTED_SECURITY = "listed_security"
    FUND = "fund"
    RESTRICTED_COMPENSATION = "restricted_compensation"
    PROPERTY = "property"  # own use
    INVESTMENT_PROPERTY = "investment_property"
    RETIREMENT_AND_INSURANCE = "retirement_and_insurance"
    RECEIVABLE = "receivable"
    OTHER_ASSET = "other_asset"
    TAX_RECEIVABLE = "tax_receivable"  # an income-tax refund that is due

    CREDIT_CARD = "credit_card"
    LOAN = "loan"
    MORTGAGE = "mortgage"
    TAX_PAYABLE = "tax_payable"
    OTHER_LIABILITY = "other_liability"

    OPENING_BALANCE = "opening_balance"
    UNEXPLAINED_GAP = "unexplained_gap"
    OWNER_EQUITY = "owner_equity"
    VALUATION_RESERVE = "valuation_reserve"  # the other side of a manual revaluation

    OPERATING_INCOME = "operating_income"
    INTEREST_INCOME = "interest_income"
    DIVIDEND_INCOME = "dividend_income"
    INVESTMENT_GAIN = "investment_gain"
    FX_GAIN = "fx_gain"

    OPERATING_EXPENSE = "operating_expense"
    INTEREST_EXPENSE = "interest_expense"
    INVESTMENT_FEE = "investment_fee"
    WITHHOLDING_TAX = "withholding_tax"
    INVESTMENT_LOSS = "investment_loss"
    FX_LOSS = "fx_loss"


#: The one account type that an account of each nature has.
ACCOUNT_TYPE_BY_NATURE: Mapping[AccountNature, AccountType] = MappingProxyType(
    {
        AccountNature.CASH: AccountType.ASSET,
        AccountNature.CASH_IN_TRANSIT: AccountType.ASSET,
        AccountNature.LISTED_SECURITY: AccountType.ASSET,
        AccountNature.FUND: AccountType.ASSET,
        AccountNature.RESTRICTED_COMPENSATION: AccountType.ASSET,
        AccountNature.PROPERTY: AccountType.ASSET,
        AccountNature.INVESTMENT_PROPERTY: AccountType.ASSET,
        AccountNature.RETIREMENT_AND_INSURANCE: AccountType.ASSET,
        AccountNature.RECEIVABLE: AccountType.ASSET,
        AccountNature.OTHER_ASSET: AccountType.ASSET,
        AccountNature.TAX_RECEIVABLE: AccountType.ASSET,
        AccountNature.CREDIT_CARD: AccountType.LIABILITY,
        AccountNature.LOAN: AccountType.LIABILITY,
        AccountNature.MORTGAGE: AccountType.LIABILITY,
        AccountNature.TAX_PAYABLE: AccountType.LIABILITY,
        AccountNature.OTHER_LIABILITY: AccountType.LIABILITY,
        AccountNature.OPENING_BALANCE: AccountType.EQUITY,
        AccountNature.UNEXPLAINED_GAP: AccountType.EQUITY,
        AccountNature.OWNER_EQUITY: AccountType.EQUITY,
        AccountNature.VALUATION_RESERVE: AccountType.EQUITY,
        AccountNature.OPERATING_INCOME: AccountType.INCOME,
        AccountNature.INTEREST_INCOME: AccountType.INCOME,
        AccountNature.DIVIDEND_INCOME: AccountType.INCOME,
        AccountNature.INVESTMENT_GAIN: AccountType.INCOME,
        AccountNature.FX_GAIN: AccountType.INCOME,
        AccountNature.OPERATING_EXPENSE: AccountType.EXPENSE,
        AccountNature.INTEREST_EXPENSE: AccountType.EXPENSE,
        AccountNature.INVESTMENT_FEE: AccountType.EXPENSE,
        AccountNature.WITHHOLDING_TAX: AccountType.EXPENSE,
        AccountNature.INVESTMENT_LOSS: AccountType.EXPENSE,
        AccountNature.FX_LOSS: AccountType.EXPENSE,
    }
)

#: Natures of the accounts that only the system keeps. A person cannot set them.
SYSTEM_ONLY_NATURES: frozenset[AccountNature] = frozenset(
    {
        AccountNature.CASH_IN_TRANSIT,
        AccountNature.OPENING_BALANCE,
        AccountNature.UNEXPLAINED_GAP,
        AccountNature.VALUATION_RESERVE,
    }
)

#: What each nature holds, for the model that suggests the nature of an account. One entry for every nature that
#: a person can choose, except ``owner_equity``: it is the only choice of an equity account, so nothing is asked.
NATURE_DEFINITIONS: Mapping[AccountNature, str] = MappingProxyType(
    {
        AccountNature.CASH: "Money that can be spent or withdrawn on demand: bank accounts, e-wallets, cash in "
        "hand and uninvested cash at a broker.",
        AccountNature.LISTED_SECURITY: "Shares, exchange-traded funds and bonds that trade on a market.",
        AccountNature.FUND: "Units of an investment fund that the fund itself sells and buys back, such as a unit "
        "trust or mutual fund.",
        AccountNature.RESTRICTED_COMPENSATION: "Shares or options that an employer granted as pay, such as RSUs, "
        "stock options and ESOPs.",
        AccountNature.PROPERTY: "Property that the person uses, such as the home they live in.",
        AccountNature.INVESTMENT_PROPERTY: "Property held to rent out or to sell for a gain.",
        AccountNature.RETIREMENT_AND_INSURANCE: "Retirement savings and insurance with a cash value, such as "
        "pension funds and endowment plans.",
        AccountNature.RECEIVABLE: "Money that another person or organization owes, such as money lent or a deposit "
        "to be returned.",
        AccountNature.OTHER_ASSET: "An asset that no other asset nature describes.",
        AccountNature.TAX_RECEIVABLE: "An income tax refund that is due.",
        AccountNature.CREDIT_CARD: "The balance owed on a credit card or charge card.",
        AccountNature.LOAN: "Money borrowed that is not secured on property, such as a personal, car or study loan.",
        AccountNature.MORTGAGE: "A loan secured on property.",
        AccountNature.TAX_PAYABLE: "Tax that is owed and not yet paid.",
        AccountNature.OTHER_LIABILITY: "A debt that no other liability nature describes.",
        AccountNature.OPERATING_INCOME: "Everyday income, such as salary and refunds, and any income that no other "
        "income nature describes.",
        AccountNature.INTEREST_INCOME: "Interest earned on deposits or on money lent.",
        AccountNature.DIVIDEND_INCOME: "Dividends and distributions from investments.",
        AccountNature.INVESTMENT_GAIN: "Gains from selling or revaluing investments.",
        AccountNature.FX_GAIN: "Gains from exchanging currencies.",
        AccountNature.OPERATING_EXPENSE: "Everyday spending, and any expense that no other expense nature describes.",
        AccountNature.INTEREST_EXPENSE: "Interest paid on borrowed money.",
        AccountNature.INVESTMENT_FEE: "Fees for buying, holding or managing investments.",
        AccountNature.WITHHOLDING_TAX: "Tax withheld from investment income before it is paid out.",
        AccountNature.INVESTMENT_LOSS: "Losses from selling or revaluing investments.",
        AccountNature.FX_LOSS: "Losses from exchanging currencies.",
    }
)

_SECURITY_HOLDINGS = frozenset({AccountNature.LISTED_SECURITY, AccountNature.FUND})


def compatible_natures(nature: AccountNature) -> frozenset[AccountNature]:
    """The confirmed natures of an account that automation may still use when it is about to post ``nature``."""
    return _SECURITY_HOLDINGS if nature in _SECURITY_HOLDINGS else frozenset({nature})


# The cash rule that the cash-flow statement applies when no statement names the cash accounts.
# Migration ``0086_account_nature`` keeps its own copy.
_STATEMENT_CASH_ACCOUNT_CODE = "AUTO-BANK"
_CASH_CODE_PREFIXES = ("100", "101", "102", "CASH", "BANK")
_CASH_NAME_KEYWORDS = ("cash", "bank", "checking", "savings", "money market", "petty cash")


def looks_like_cash_account(*, name: str, code: str | None) -> bool:
    """Whether the name or the code of an asset account reads as cash. A securities code contradicts both."""
    normalized_code = (code or "").strip().upper()
    if normalized_code in NON_CASH_ASSET_CODES:
        return False
    return (
        code == _STATEMENT_CASH_ACCOUNT_CODE
        or normalized_code.startswith(_CASH_CODE_PREFIXES)
        or any(keyword in name.lower() for keyword in _CASH_NAME_KEYWORDS)
    )


def suggest_account_nature(
    *, account_type: AccountType, name: str, code: str | None, custody_bound: bool = False
) -> AccountNature | None:
    """What code can guess about an account that nobody has classified. ``None`` when the evidence is weak.

    ``custody_bound`` means that a bank or card statement of the account exists. A suggestion never becomes
    ``Account.nature``, which holds only what was confirmed. The reports use it until a person says otherwise.
    """
    if account_type is AccountType.EQUITY:
        return AccountNature.OWNER_EQUITY  # the only nature that a person can give an equity account
    if (code or "").strip().upper() in NON_CASH_ASSET_CODES:
        return None
    if account_type is AccountType.ASSET and (custody_bound or looks_like_cash_account(name=name, code=code)):
        return AccountNature.CASH
    if account_type is AccountType.LIABILITY and custody_bound:
        return AccountNature.CREDIT_CARD
    return None


__all__ = [
    "ACCOUNT_TYPE_BY_NATURE",
    "NATURE_DEFINITIONS",
    "SYSTEM_ONLY_NATURES",
    "AccountNature",
    "compatible_natures",
    "looks_like_cash_account",
    "suggest_account_nature",
]
