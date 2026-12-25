"""Identity-owned user-settings wire vocabulary."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from src.audit import Currency, InvalidCurrencyError


@dataclass(frozen=True, slots=True)
class UserContext:
    """Read-only published tenant context owned by identity."""

    user_id: UUID
    base_currency: str
    ai_settings: Mapping[str, int]


class BaseCurrencyResponse(BaseModel):
    """Effective base reporting currency for the current user."""

    base_currency: str


class BaseCurrencyUpdate(BaseModel):
    """Update payload for the current user's base reporting currency."""

    base_currency: str

    @field_validator("base_currency")
    @classmethod
    def validate_iso_4217(cls, value: str) -> str:
        try:
            return Currency(value).code
        except InvalidCurrencyError as exc:
            raise ValueError(str(exc)) from exc


class UserAiSettingsUpdate(BaseModel):
    """AI feature flag settings that can be overridden per user."""

    enable_ai_classification: bool | None = None
    #: The tokens that the pictures in the files of one upload may cost. 0: the first pass only.
    look_budget_tokens: int | None = Field(default=None, ge=0)


class UserAiSettingsResponse(BaseModel):
    """Effective AI feature settings for the current user."""

    enable_ai_classification: bool
    look_budget_tokens: int


__all__ = [
    "BaseCurrencyResponse",
    "BaseCurrencyUpdate",
    "UserAiSettingsResponse",
    "UserAiSettingsUpdate",
    "UserContext",
]
