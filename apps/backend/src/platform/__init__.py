"""``platform`` — rate limiting, shared domain errors and shared ORM foundations."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from src.platform.base import (
    BadGatewayError,
    BaseAppException,
    BaseResponse,
    ConflictError,
    ContentTooLargeError,
    CurrencyCode,
    DomainError,
    ForbiddenError,
    GatewayTimeoutError,
    InternalServiceError,
    ListResponse,
    MoneyAmount,
    NonNegativeMoneyAmount,
    Percent,
    PreconditionFailedError,
    Quantity,
    ResourceNotFoundError,
    ServiceUnavailableError,
    TooManyRequestsError,
    UnauthorizedError,
    ValidationFailedError,
    default_list,
    default_obj,
    extract_pg_sqlstate,
    is_unique_violation,
    require_base_currency,
    validate_internal_action_href,
)

from src.platform.orm.app_config import BASE_CURRENCY_KEY
from src.platform.orm.base import TimestampMixin, UserOwnedMixin, UUIDMixin

_EXTENSION_EXPORTS = {
    "RateLimitConfig",
    "RateLimiter",
    "RateLimitState",
    "get_app_config_value",
    "get_client_ip",
    "get_owned_or_raise",
    "paginate",
}

__all__ = [
    "BASE_CURRENCY_KEY",
    "BadGatewayError",
    "BaseAppException",
    "BaseResponse",
    "ConflictError",
    "ContentTooLargeError",
    "CurrencyCode",
    "DomainError",
    "ForbiddenError",
    "GatewayTimeoutError",
    "InternalServiceError",
    "ListResponse",
    "MoneyAmount",
    "NonNegativeMoneyAmount",
    "Percent",
    "PreconditionFailedError",
    "Quantity",
    "RateLimitConfig",
    "RateLimitState",
    "RateLimiter",
    "ResourceNotFoundError",
    "ServiceUnavailableError",
    "TimestampMixin",
    "TooManyRequestsError",
    "UUIDMixin",
    "UnauthorizedError",
    "UserOwnedMixin",
    "ValidationFailedError",
    "default_list",
    "default_obj",
    "extract_pg_sqlstate",
    "get_app_config_value",
    "get_client_ip",
    "get_owned_or_raise",
    "is_unique_violation",
    "paginate",
    "register_orm",
    "require_base_currency",
    "validate_internal_action_href",
]


def register_orm() -> None:
    """Register platform ORM mappers on Base.metadata."""
    from src.platform.extension import sql as _sql  # noqa: F401
    from src.platform.orm import app_config as _app_config  # noqa: F401


def __getattr__(name: str) -> object:
    """Resolve extension exports lazily so base DTOs stay cycle-free."""
    if name not in _EXTENSION_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module("src.platform.extension"), name)
    globals()[name] = value
    return value


if TYPE_CHECKING:
    from src.platform.extension import (
        RateLimitConfig,
        RateLimiter,
        RateLimitState,
        get_app_config_value,
        get_client_ip,
        get_owned_or_raise,
        paginate,
    )
