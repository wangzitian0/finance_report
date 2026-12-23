"""Pure structural protocols and immutable views for ``ledger`` read ports."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from dataclasses import dataclass

from src.audit import JournalEntrySourceType
from src.audit.money import Currency, Money
from src.ledger.base.nature import AccountNature
from src.ledger.base.vocabulary import AccountType, Direction, JournalEntryAuthorityState, JournalEntryStatus


class AccountLike(Protocol):
    """Structural contract for a ledger account passed across bounded contexts."""

    id: UUID
    user_id: UUID
    name: str
    type: AccountType
    currency: str
    is_active: bool
    is_system: bool
    code: str | None
    parent_id: UUID | None


class JournalLineLike(Protocol):
    """Structural contract for a ledger journal line passed across bounded contexts."""

    id: UUID
    journal_entry_id: UUID
    account_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    fx_rate: Decimal | None
    event_type: str | None
    tags: dict[str, Any] | None
    account: AccountLike | None

    @property
    def money(self) -> Money: ...


class JournalEntryLike(Protocol):
    """Structural contract for a ledger journal entry passed across bounded contexts."""

    id: UUID
    user_id: UUID
    entry_date: date
    memo: str
    source_type: JournalEntrySourceType
    source_id: UUID | None
    status: JournalEntryStatus
    base_currency: str | None
    lines: Sequence[JournalLineLike]


@dataclass(frozen=True)
class AccountView:
    """Immutable cross-domain snapshot of a ledger account."""

    id: UUID
    user_id: UUID
    name: str
    type: AccountType
    currency: str
    is_active: bool
    is_system: bool
    code: str | None = None
    parent_id: UUID | None = None
    description: str | None = None
    nature: AccountNature | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class JournalLineView:
    """Immutable cross-domain snapshot of a ledger journal line."""

    id: UUID
    journal_entry_id: UUID
    account_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    fx_rate: Decimal | None = None
    event_type: str | None = None
    tags: dict[str, Any] | None = None
    account: AccountView | None = None

    @property
    def money(self) -> Money:
        """Return ``amount`` paired with validated ``currency``."""
        return Money(self.amount, Currency.of(self.currency))


@dataclass(frozen=True)
class AssetJournalLegView:
    """Immutable projection of an active asset-account journal leg."""

    line_id: UUID
    account_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    entry_date: date
    journal_entry_id: UUID


@dataclass(frozen=True)
class JournalEntryView:
    """Immutable cross-domain snapshot of a ledger journal entry."""

    id: UUID
    user_id: UUID
    entry_date: date
    memo: str
    source_type: JournalEntrySourceType
    source_id: UUID | None
    status: JournalEntryStatus
    base_currency: str | None = None
    lines: tuple[JournalLineView, ...] = ()
    decision_authority_state: JournalEntryAuthorityState = JournalEntryAuthorityState.LEGACY_UNPROVEN
    decision_anchor_id: UUID | None = None


@dataclass(frozen=True)
class JournalLineEntryPairView:
    """Immutable pair of a journal entry view and one of its lines."""

    entry: JournalEntryView
    line: JournalLineView


@dataclass(frozen=True)
class DividendJournalLineView:
    """Immutable projection of an active dividend-account journal line."""

    line_currency: str
    account_currency: str
    amount: Decimal
    direction: Direction
    entry_date: date


@dataclass(frozen=True)
class AccountBalanceAggregateRow:
    """SQL-aggregated balance and native-currency balance per account."""

    account_id: UUID
    balance: Decimal
    native_balance: Decimal


@dataclass(frozen=True)
class AccountSourceTypeRow:
    """Distinct journal entry source type observed for an account."""

    account_id: UUID
    source_type: JournalEntrySourceType


@dataclass(frozen=True)
class NetIncomeBucketRow:
    """SQL-aggregated P&L amount bucket by currency, account type, and direction."""

    currency: str
    account_type: AccountType
    direction: Direction
    total: Decimal


@dataclass(frozen=True)
class EquityTranslationLineView:
    """Foreign-currency ledger line projection for equity translation variance."""

    journal_entry_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    fx_rate: Decimal | None
    entry_date: date
    base_currency: str | None
    account_type: AccountType


@dataclass(frozen=True)
class NetWorthLedgerBucketRow:
    """SQL-aggregated asset/liability bucket for net worth timeseries."""

    account_id: UUID
    account_type: AccountType
    account_name: str
    currency: str
    direction: Direction
    total: Decimal
    entry_date: date | None = None


@dataclass(frozen=True)
class CategoryBreakdownBucketRow:
    """SQL-aggregated income/expense bucket for category breakdown."""

    account_id: UUID
    currency: str
    direction: Direction
    total: Decimal


@dataclass(frozen=True)
class CashEventRowView:
    """Immutable projection of one line belonging to a cash-touching journal entry."""

    line_id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    event_type: str | None
    economic_category: str | None
    gap_start: str | None
    gap_end: str | None
    account_id: UUID
    entry_id: UUID
    entry_date: date
    memo: str
    source_type: JournalEntrySourceType
    source_id: UUID | None
    decision_anchor_id: UUID | None
    decision_authority_state: JournalEntryAuthorityState


__all__ = [
    "AccountBalanceAggregateRow",
    "AccountLike",
    "AccountSourceTypeRow",
    "AccountView",
    "AssetJournalLegView",
    "CashEventRowView",
    "CategoryBreakdownBucketRow",
    "DividendJournalLineView",
    "EquityTranslationLineView",
    "JournalEntryLike",
    "JournalEntryView",
    "JournalLineEntryPairView",
    "JournalLineLike",
    "JournalLineView",
    "NetIncomeBucketRow",
    "NetWorthLedgerBucketRow",
]
