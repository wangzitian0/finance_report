"""``platform.extension`` — the impure edges: ORM, session and request middleware.

Depends on ``src.database`` (the shared ORM Base/session) and on the package's own
``base``. It holds the request :class:`RateLimiter` middleware
(``rate_limit.py``), the shared owned-row/pagination query helpers
(``queries.py``) and the ``outbox`` table model (``sql.py``).
"""

from __future__ import annotations

from src.platform.extension.queries import get_app_config_value, get_owned_or_raise, paginate
from src.platform.extension.rate_limit import (
    RateLimitConfig,
    RateLimiter,
    RateLimitState,
    get_client_ip,
)

__all__ = [
    "RateLimitConfig",
    "RateLimitState",
    "RateLimiter",
    "get_app_config_value",
    "get_client_ip",
    "get_owned_or_raise",
    "paginate",
]
