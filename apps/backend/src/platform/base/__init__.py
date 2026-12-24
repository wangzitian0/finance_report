"""``platform.base`` — the pure core: domain errors, response schemas and value checks.

No I/O, no ORM, no session: this layer never imports the package's own
``extension`` layer (the gate enforces it).
"""

from __future__ import annotations

from src.platform.base.currency import require_base_currency
from src.platform.base.errors import (
    BadGatewayError,
    BaseAppException,
    ConflictError,
    ContentTooLargeError,
    DomainError,
    ForbiddenError,
    GatewayTimeoutError,
    InternalServiceError,
    PreconditionFailedError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    TooManyRequestsError,
    UnauthorizedError,
    ValidationFailedError,
    extract_pg_sqlstate,
    is_unique_violation,
)
from src.platform.base.href import validate_internal_action_href
from src.platform.base.schemas import (
    BaseResponse,
    CurrencyCode,
    ListResponse,
    MoneyAmount,
    NonNegativeMoneyAmount,
    Percent,
    Quantity,
    default_list,
    default_obj,
)

__all__ = [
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
    "ResourceNotFoundError",
    "ServiceUnavailableError",
    "TooManyRequestsError",
    "UnauthorizedError",
    "ValidationFailedError",
    "default_list",
    "default_obj",
    "extract_pg_sqlstate",
    "is_unique_violation",
    "require_base_currency",
    "validate_internal_action_href",
]
