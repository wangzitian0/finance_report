"""Ledger account creation/update value objects."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from src.ledger.base.nature import AccountNature
from src.ledger.base.vocabulary import AccountType
from src.platform import CurrencyCode

NameStr = Annotated[str, Field(min_length=1, max_length=255)]
CodeStr = Annotated[str, Field(max_length=50)]
DescStr = Annotated[str, Field(max_length=500)]


class AccountBase(BaseModel):
    name: NameStr
    code: CodeStr | None = None
    type: AccountType
    currency: CurrencyCode = "SGD"
    parent_id: UUID | None = None
    description: DescStr | None = None


class AccountCreate(AccountBase):
    nature: AccountNature | None = None
    """The nature that the person confirms. Code that creates an account states it to ``create_account``."""


class AccountUpdate(BaseModel):
    name: NameStr | None = None
    code: CodeStr | None = None
    description: DescStr | None = None
    parent_id: UUID | None = None
    is_active: bool | None = None
    nature: AccountNature | None = None
    """A person's confirmation. An explicit ``null`` takes it back, and the program's suggestion applies again."""
