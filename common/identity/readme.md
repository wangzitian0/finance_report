# `identity` — Users, Authentication & Tenant Settings

Owns the `User` aggregate (`uq_users_email_normalized` via `normalize_email`), tenant `base_currency` + `ai_settings` resolution (`UserContext`), and JWT authentication services (`apps/backend/src/identity/`; the `/auth` HTTP delivery router lives in `apps/backend/src/routers/auth.py`, and `AiFeedback` classification feedback lives in `reconciliation`).

## Authentication & Security Model

- **Tokens**: HS256 JWT (`SECRET_KEY`), read from `Authorization: Bearer <jwt>` or the `finance_access_token` HttpOnly cookie (`POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/logout` 204). Never trust `X-User-Id` headers.
- **Passwords & throttling**: Bcrypt salted hashes; constant-time verification; IP rate limiting via `platform` (`auth_rate_limiter`, `register_rate_limiter`). Protected runtimes fail closed in `boot.py` on weak `SECRET_KEY`.
- **Tenant settings SSOT**: `extension/settings.py` owns `get_operator_base_currency`, `get_effective_base_currency`, `set_base_currency`, `get_user_ai_settings`, `update_user_ai_settings`, and `get_user_context` (`UserContext`); routers hold no inline SQL on `users`.

### Wire vocabulary ownership

`base/types/` exports pure auth, user, AI-settings, and `UserContext` DTOs (`__all__`); `base/repository.py` defines the `UserRepository` protocol; `extension/sql.py` implements `SqlUserRepository` and the `User` ORM model; `extension/settings.py` implements tenant settings queries/mutations; `extension/account_purge.py` handles test-account cleanup (`apps/backend/scripts/purge_test_accounts.py`).
