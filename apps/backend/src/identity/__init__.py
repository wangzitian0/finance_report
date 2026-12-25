"""``identity`` — users and authentication domain package."""

from __future__ import annotations

from typing import TYPE_CHECKING

_BASE_EXPORTS = {
    "AUTH_COOKIE_NAME",
    "AuthResponse",
    "BaseCurrencyResponse",
    "BaseCurrencyUpdate",
    "LoginRequest",
    "RegisterRequest",
    "UserAiSettingsResponse",
    "UserAiSettingsUpdate",
    "UserContext",
    "UserRepository",
    "normalize_email",
}
_EXTENSION_EXPORTS = {
    "DEFAULT_TEST_EMAIL_PATTERN",
    "PERSISTENT_TEST_EMAILS",
    "PurgeReport",
    "SqlUserRepository",
    "auth_rate_limiter",
    "bind_authenticated_user_context",
    "create_access_token",
    "decode_access_token",
    "get_current_user_id",
    "get_effective_base_currency",
    "get_operator_base_currency",
    "get_user_ai_overrides",
    "get_user_ai_settings",
    "get_user_reporting_standard",
    "get_user_context",
    "hash_password",
    "is_safe_purge_environment",
    "oauth2_scheme",
    "purge_test_accounts",
    "register_rate_limiter",
    "register_user",
    "set_base_currency",
    "set_user_reporting_standard",
    "update_user_ai_settings",
    "user_exists",
    "verify_password",
}

__all__ = [
    "AUTH_COOKIE_NAME",
    "AuthResponse",
    "BaseCurrencyResponse",
    "BaseCurrencyUpdate",
    "DEFAULT_TEST_EMAIL_PATTERN",
    "LoginRequest",
    "PERSISTENT_TEST_EMAILS",
    "PurgeReport",
    "RegisterRequest",
    "SqlUserRepository",
    "UserAiSettingsResponse",
    "UserAiSettingsUpdate",
    "UserContext",
    "UserRepository",
    "auth_rate_limiter",
    "bind_authenticated_user_context",
    "create_access_token",
    "decode_access_token",
    "get_current_user_id",
    "get_effective_base_currency",
    "get_operator_base_currency",
    "get_user_ai_overrides",
    "get_user_ai_settings",
    "get_user_reporting_standard",
    "get_user_context",
    "hash_password",
    "is_safe_purge_environment",
    "normalize_email",
    "oauth2_scheme",
    "purge_test_accounts",
    "register_orm",
    "register_rate_limiter",
    "register_user",
    "set_base_currency",
    "set_user_reporting_standard",
    "update_user_ai_settings",
    "user_exists",
    "verify_password",
]


def register_orm() -> None:
    """Register identity ORM mappers on Base.metadata without loading transport."""
    from src.identity.extension import sql as _sql  # noqa: F401


def __getattr__(name: str) -> object:
    """Lazily resolve a published symbol from its owning layer (PEP 562)."""
    if name in _BASE_EXPORTS:
        from src.identity import base

        return getattr(base, name)
    if name in _EXTENSION_EXPORTS:
        from src.identity import extension

        return getattr(extension, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if TYPE_CHECKING:  # pragma: no cover - static type-checker view of the lazy exports
    from src.identity.base import (
        AUTH_COOKIE_NAME,
        AuthResponse,
        BaseCurrencyResponse,
        BaseCurrencyUpdate,
        LoginRequest,
        RegisterRequest,
        UserAiSettingsResponse,
        UserAiSettingsUpdate,
        UserContext,
        UserRepository,
        normalize_email,
    )
    from src.identity.extension import (
        DEFAULT_TEST_EMAIL_PATTERN,
        PERSISTENT_TEST_EMAILS,
        PurgeReport,
        SqlUserRepository,
        auth_rate_limiter,
        bind_authenticated_user_context,
        create_access_token,
        decode_access_token,
        get_current_user_id,
        get_effective_base_currency,
        get_operator_base_currency,
        get_user_ai_overrides,
        get_user_ai_settings,
        get_user_context,
        get_user_reporting_standard,
        hash_password,
        is_safe_purge_environment,
        oauth2_scheme,
        purge_test_accounts,
        register_rate_limiter,
        register_user,
        set_base_currency,
        set_user_reporting_standard,
        update_user_ai_settings,
        user_exists,
        verify_password,
    )
