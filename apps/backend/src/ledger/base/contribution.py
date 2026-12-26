"""Pure journal contribution values published to package consumers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.ledger.base.vocabulary import AccountType, Direction


@dataclass(frozen=True, slots=True)
class JournalLineContribution:
    line_id: UUID
    account_id: UUID
    account_type: AccountType
    direction: Direction
    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class ResolvedJournalContribution:
    entry_id: UUID
    entry_date: date
    lines: tuple[JournalLineContribution, ...]

    @property
    def input_refs(self) -> tuple[str, ...]:
        return (f"journal_entry:{self.entry_id}", *(f"journal_line:{line.line_id}" for line in self.lines))
