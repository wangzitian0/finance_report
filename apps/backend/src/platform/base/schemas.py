"""Shared Pydantic schema primitives for L1-L4 packages."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Any, Generic, TypeVar

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from src.audit import normalize_currency_code

T = TypeVar("T")
_V = TypeVar("_V")


def default_list() -> Any:
    """Return an empty list default factory for Pydantic models."""
    return Field(default_factory=lambda: [])


def default_obj(factory: Callable[[], _V]) -> _V:  # noqa: UP047
    """Return a default factory wrapping `factory` for Pydantic models."""
    return Field(default_factory=factory)


CurrencyCode = Annotated[str, BeforeValidator(normalize_currency_code), Field(min_length=3, max_length=3)]
MoneyAmount = Annotated[Decimal, Field(decimal_places=2)]
NonNegativeMoneyAmount = Annotated[Decimal, Field(decimal_places=2, ge=Decimal("0"))]
Quantity = Annotated[Decimal, Field(decimal_places=6)]
Percent = Annotated[Decimal, Field(decimal_places=2)]


class BaseResponse(BaseModel):
    """Base for all response schemas with from_attributes config."""

    model_config = ConfigDict(from_attributes=True)


class ListResponse(BaseModel, Generic[T]):  # noqa: UP046
    """Generic list response with item count."""

    items: list[T]
    total: int
