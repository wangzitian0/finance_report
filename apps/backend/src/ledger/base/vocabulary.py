"""Pure ledger domain vocabulary and enum definitions.

This module houses the core classification enums and constants of the double-entry
bookkeeping bounded context (Layer 3 domain). It has zero dependencies on ORM,
SQLAlchemy, database persistence, or runtime configuration.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from typing import Literal

from src.audit import JournalEntrySourceType

DEFAULT_BASE_CURRENCY = "SGD"
INVESTMENTS_ACCOUNT_CODE = "1310"
NON_CASH_ASSET_CODES: frozenset[str] = frozenset({"1210", "1300", INVESTMENTS_ACCOUNT_CODE, "AUTO-ASSET"})
LOANS_PAYABLE_ACCOUNT_CODE = "2210"
REALIZED_FX_GAIN_NAME = "Realized FX Gain"
#: ``4210`` is the dividend income code. Older rows named ``REALIZED_FX_GAIN_NAME`` still carry it.
REALIZED_FX_GAIN_CODE = "4320"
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


DEFAULT_BALANCE_SHEET_PREFIX_CODES: dict[AccountType, tuple[str, str]] = {
    AccountType.ASSET: ("Investments (", INVESTMENTS_ACCOUNT_CODE),
    AccountType.LIABILITY: ("Loans Payable (", LOANS_PAYABLE_ACCOUNT_CODE),
}


def general_account_name(account_type: AccountType, currency: str) -> str:
    """Return canonical fallback account name for a type and ISO currency."""
    return f"General {account_type.value.capitalize()} ({currency.strip().upper()})"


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


ConfidenceTier = Literal["DETERMINISTIC", "TRUSTED", "MANUAL_TRUSTED", "HIGH", "MEDIUM", "LOW"]

_CONFIDENCE_TIER_RANK: dict[str, int] = {
    "LOW": 0,
    "MEDIUM": 1,
    "HIGH": 2,
    "MANUAL_TRUSTED": 3,
    "TRUSTED": 3,
    "DETERMINISTIC": 4,
}


#: On the lines of an entry whose other side a person chose. The whole book does not name such a row again.
NAMED_BY_TAG = "named_by"
#: On the counter line of an entry whose category nobody is sure of: the best guess of the first pass.
TO_CONFIRM_TAG = "to_confirm"


def worst_confidence_tier(tiers: Iterable[str | None], *, default: str | None = None) -> str | None:
    """Return the least-trusted tier, failing closed for unknown values."""
    present = [str(tier).upper() for tier in tiers if tier]
    if not present:
        return default
    return min(present, key=lambda tier: _CONFIDENCE_TIER_RANK.get(tier, -1))


_SOURCE_TYPE_TIERS: dict[str, ConfidenceTier] = {
    "manual": "TRUSTED",
    "user_confirmed": "HIGH",
    "auto_matched": "MEDIUM",
    "auto_parsed": "LOW",
    "bank_statement": "LOW",
    "system": "LOW",
    "fx_revaluation": "LOW",
    "book": "HIGH",
}


def derive_confidence_tier(
    source_type: JournalEntrySourceType | str | None,
) -> ConfidenceTier:
    """Map a journal ``source_type`` to the UI confidence tier contract."""
    if source_type is None:
        return "LOW"
    value = source_type.value if isinstance(source_type, JournalEntrySourceType) else str(source_type)
    return _SOURCE_TYPE_TIERS.get(value, "LOW")
