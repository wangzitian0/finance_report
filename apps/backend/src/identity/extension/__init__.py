"""``identity.extension`` — the impure edges: ORM, crypto, transport, observability.

Depends on ``src.database`` (ORM), the ``platform`` package (rate limiter), the
``observability`` package, and FastAPI transport. This is where the package
reaches across to I/O and other packages; the ``base`` layer stays pure behind the
``UserRepository`` port this layer satisfies.

Symbols are exposed **lazily** (PEP 562 ``__getattr__``) so importing this layer's
ORM module for its registration side effect (``import src.identity.extension.sql``)
does NOT eagerly pull the FastAPI-dependent transport (``api/``) or auth dependency
— keeping ORM registration importable in the FastAPI-free tooling environment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# Each published name -> the submodule that defines it (the symbol name is the key
# itself). The ``api`` (routers) and ``auth`` (oauth2_scheme/get_current_user_id)
# modules import FastAPI, so they are resolved on demand, not at layer-import time.
_LAZY = {
    "DEFAULT_TEST_EMAIL_PATTERN": "src.identity.extension.account_purge",
    "PERSISTENT_TEST_EMAILS": "src.identity.extension.account_purge",
    "PurgeReport": "src.identity.extension.account_purge",
    "is_safe_purge_environment": "src.identity.extension.account_purge",
    "purge_test_accounts": "src.identity.extension.account_purge",
    "auth_router": "src.identity.extension.api",
    "get_me": "src.identity.extension.api",
    "login": "src.identity.extension.api",
    "register": "src.identity.extension.api",
    "get_current_user_id": "src.identity.extension.auth",
    "oauth2_scheme": "src.identity.extension.auth",
    "bind_authenticated_user_context": "src.identity.extension.observability",
    "auth_rate_limiter": "src.identity.extension.rate_limit",
    "register_rate_limiter": "src.identity.extension.rate_limit",
    "register_user": "src.identity.extension.registration",
    "create_access_token": "src.identity.extension.security",
    "decode_access_token": "src.identity.extension.security",
    "hash_password": "src.identity.extension.security",
    "verify_password": "src.identity.extension.security",
    "get_effective_base_currency": "src.identity.extension.settings",
    "get_operator_base_currency": "src.identity.extension.settings",
    "get_user_ai_settings": "src.identity.extension.settings",
    "get_user_context": "src.identity.extension.settings",
    "set_base_currency": "src.identity.extension.settings",
    "update_user_ai_settings": "src.identity.extension.settings",
    "SqlUserRepository": "src.identity.extension.sql",
    "User": "src.identity.extension.sql",
    "get_user_ai_overrides": "src.identity.extension.sql",
}

__all__ = [
    "DEFAULT_TEST_EMAIL_PATTERN",
    "PERSISTENT_TEST_EMAILS",
    "PurgeReport",
    "SqlUserRepository",
    "User",
    "get_user_ai_overrides",
    "auth_rate_limiter",
    "auth_router",
    "bind_authenticated_user_context",
    "create_access_token",
    "decode_access_token",
    "get_current_user_id",
    "get_effective_base_currency",
    "get_me",
    "get_operator_base_currency",
    "get_user_ai_settings",
    "get_user_context",
    "hash_password",
    "is_safe_purge_environment",
    "login",
    "oauth2_scheme",
    "purge_test_accounts",
    "register",
    "register_rate_limiter",
    "register_user",
    "set_base_currency",
    "update_user_ai_settings",
    "verify_password",
]


def __getattr__(name: str) -> object:
    """Lazily import and return a published extension symbol (PEP 562)."""
    module_path = _LAZY.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(module_path), name)


if TYPE_CHECKING:  # pragma: no cover - static type-checker view of the lazy exports
    from src.identity.extension.account_purge import (
        DEFAULT_TEST_EMAIL_PATTERN,
        PERSISTENT_TEST_EMAILS,
        PurgeReport,
        is_safe_purge_environment,
        purge_test_accounts,
    )
    from src.identity.extension.api import (
        auth_router,
        get_me,
        login,
        register,
    )
    from src.identity.extension.auth import get_current_user_id, oauth2_scheme
    from src.identity.extension.observability import bind_authenticated_user_context
    from src.identity.extension.rate_limit import auth_rate_limiter, register_rate_limiter
    from src.identity.extension.registration import register_user
    from src.identity.extension.security import (
        create_access_token,
        decode_access_token,
        hash_password,
        verify_password,
    )
    from src.identity.extension.settings import (
        get_effective_base_currency,
        get_operator_base_currency,
        get_user_ai_settings,
        get_user_context,
        set_base_currency,
        update_user_ai_settings,
    )
    from src.identity.extension.sql import SqlUserRepository, User, get_user_ai_overrides
