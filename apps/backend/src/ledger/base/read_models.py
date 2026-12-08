"""Pure structural protocols and immutable views for ``ledger`` read ports."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from dataclasses import dataclass

from src.audit import JournalEntrySourceType
from src.ledger.base.vocabulary import AccountType, Direction, JournalEntryStatus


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


__all__ = [
    "AccountLike",
    "AccountView",
    "DividendJournalLineView",
    "JournalEntryLike",
    "JournalEntryView",
    "JournalLineEntryPairView",
    "JournalLineLike",
    "JournalLineView",
]
