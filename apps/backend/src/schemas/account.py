"""Pydantic transport schemas for accounts (re-exporting ledger base input VOs)."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from src.ledger import (
    AccountBase,
    AccountCreate,
    AccountNature,
    AccountType,
    AccountUpdate,
    CodeStr,
    DescStr,
    NameStr,
)
from src.schemas.base import BaseResponse, CurrencyCode, ListResponse, MoneyAmount

MemoStr = Annotated[str, Field(min_length=1, max_length=500)]


class OpeningBalanceRequest(BaseModel):
    entry_date: date
    balances: dict[UUID, Annotated[Decimal, Field(gt=Decimal("0"), decimal_places=2)]]
    currency: CurrencyCode | None = None
    memo: MemoStr = "Opening balances"


class OpeningBalanceReadinessResponse(BaseModel):
    needs_opening_balance: bool
    has_activity: bool
    has_opening_entry: bool
    earliest_activity_date: date | None = None


class AccountNatureSuggestionResponse(BaseModel):
    """What one request for model suggestions did. No account is classified by it."""

    asked: int
    suggested: int


class AccountResponse(AccountBase, BaseResponse):
    id: UUID
    user_id: UUID
    is_active: bool
    is_system: bool
    balance: MoneyAmount | None = None
    nature: AccountNature | None = None
    suggested_nature: AccountNature | None = None
    created_at: datetime
    updated_at: datetime


AccountListResponse = ListResponse[AccountResponse]

__all__ = [
    "AccountBase",
    "AccountCreate",
    "AccountListResponse",
    "AccountNatureSuggestionResponse",
    "AccountResponse",
    "AccountType",
    "AccountUpdate",
    "CodeStr",
    "DescStr",
    "MemoStr",
    "NameStr",
    "OpeningBalanceReadinessResponse",
    "OpeningBalanceRequest",
]
