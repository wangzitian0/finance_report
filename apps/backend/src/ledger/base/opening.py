"""Initial account stock, distinct from period activity."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True, slots=True)
class OpeningPosition:
    account_id: UUID
    effective_date: date
    amount: Decimal
    currency: str
    fx_rate: Decimal | None
    journal_entry_id: UUID | None
    #: It follows from the statement rows: the book opened the account. Else a person stated it.
    from_rows: bool = False
