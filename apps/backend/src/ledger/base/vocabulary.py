"""Pure ledger domain vocabulary and enum definitions.

This module houses the core classification enums and constants of the double-entry
bookkeeping bounded context (Layer 3 domain). It has zero dependencies on ORM,
SQLAlchemy, database persistence, or runtime configuration.
"""

from __future__ import annotations

import enum

DEFAULT_BASE_CURRENCY = "SGD"
INVESTMENTS_ACCOUNT_CODE = "1310"
LOANS_PAYABLE_ACCOUNT_CODE = "2210"
REALIZED_FX_GAIN_CODE = "4210"
REALIZED_FX_LOSS_CODE = "5310"


class AccountType(str, enum.Enum):
    """Account type classification.

    Follows the fundamental accounting equation:
    Assets = Liabilities + Equity + (Income - Expenses)
    """

    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"


class AccountSubtype(str, enum.Enum):
    """Structured COA subtype classification replacing English name substring checks."""

    CASH_BANK = "cash_bank"
    PROCESSING_CLEARING = "processing_clearing"
    INVESTMENT_CUSTODY = "investment_custody"
    CREDIT_CARD = "credit_card"
    LOAN_PAYABLE = "loan_payable"
    OPENING_EQUITY = "opening_equity"
    GAP_EQUITY = "gap_equity"
    OPERATING_INCOME = "operating_income"
    FX_GAIN = "fx_gain"
    OPERATING_EXPENSE = "operating_expense"
    FX_LOSS = "fx_loss"
    GENERAL_DEFAULT = "general_default"


DEFAULT_BALANCE_SHEET_PREFIX_CODES: dict[AccountType, tuple[str, str]] = {
    AccountType.ASSET: ("Investments (", INVESTMENTS_ACCOUNT_CODE),
    AccountType.LIABILITY: ("Loans Payable (", LOANS_PAYABLE_ACCOUNT_CODE),
}

_SUBTYPE_BY_CODE: dict[str, AccountSubtype] = {
    "1199": AccountSubtype.PROCESSING_CLEARING,
    INVESTMENTS_ACCOUNT_CODE: AccountSubtype.INVESTMENT_CUSTODY,
    LOANS_PAYABLE_ACCOUNT_CODE: AccountSubtype.LOAN_PAYABLE,
    "3199": AccountSubtype.OPENING_EQUITY,
    "3198": AccountSubtype.GAP_EQUITY,
    REALIZED_FX_GAIN_CODE: AccountSubtype.FX_GAIN,
    REALIZED_FX_LOSS_CODE: AccountSubtype.FX_LOSS,
    "AUTO-CARD": AccountSubtype.CREDIT_CARD,
    "AUTO-BANK": AccountSubtype.CASH_BANK,
}

_DEFAULT_SUBTYPE_BY_TYPE: dict[AccountType, AccountSubtype] = {
    AccountType.ASSET: AccountSubtype.CASH_BANK,
    AccountType.LIABILITY: AccountSubtype.CREDIT_CARD,
    AccountType.INCOME: AccountSubtype.OPERATING_INCOME,
    AccountType.EXPENSE: AccountSubtype.OPERATING_EXPENSE,
    AccountType.EQUITY: AccountSubtype.GENERAL_DEFAULT,
}


def general_account_name(account_type: AccountType, currency: str) -> str:
    """Return canonical fallback account name for a type and ISO currency."""
    return f"General {account_type.value.capitalize()} ({currency.strip().upper()})"


def derive_account_subtype(*, account_type: AccountType, code: str | None, is_system: bool = False) -> AccountSubtype:
    """Derive structured COA AccountSubtype from code and AccountType."""
    _ = is_system
    if code is not None:
        normalized_code = code.strip().upper()
        if normalized_code in _SUBTYPE_BY_CODE:
            return _SUBTYPE_BY_CODE[normalized_code]
    return _DEFAULT_SUBTYPE_BY_TYPE.get(account_type, AccountSubtype.GENERAL_DEFAULT)


class Direction(str, enum.Enum):
    """Debit or credit direction in double-entry bookkeeping."""

    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class JournalEntryStatus(str, enum.Enum):
    """Status lifecycle of a journal entry."""

    DRAFT = "draft"
    POSTED = "posted"
    RECONCILED = "reconciled"
    VOID = "void"

    @classmethod
    def _missing_(cls, value: object) -> JournalEntryStatus | None:
        if isinstance(value, str):
            val_lower = value.lower()
            for member in cls:
                if member.value == val_lower:
                    return member
        return None


class JournalEntryAuthorityState(str, enum.Enum):
    """Whether a journal row has a decision that can be used as accounting authority."""

    ANCHORED = "anchored"
    LEGACY_UNPROVEN = "legacy_unproven"
