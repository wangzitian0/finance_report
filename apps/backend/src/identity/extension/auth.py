"""Authentication domain service: resolve request-scoped user identity.

``get_current_user_id`` is the FastAPI dependency that resolves the current user
from a JWT (bearer token first, then the HttpOnly ``AUTH_COOKIE_NAME`` cookie),
validates it, verifies the user still exists, and binds the user into the log
context. ``oauth2_scheme`` is the bearer extractor. These were the pre-migration
``src/auth.py`` helpers, moved into the package's single home.

KIND_LAYER places domain services in ``extension`` (they touch I/O: the DB and
request log context). The user-existence check goes through the ``UserRepository`` port's
SQL adapter (dependency inversion).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import AUTH_REUSABLE_DB_STATE_KEY, get_session_maker
from src.identity.base.types import AUTH_COOKIE_NAME
from src.identity.extension.observability import bind_authenticated_user_context
from src.identity.extension.security import decode_access_token
from src.identity.extension.sql import SqlUserRepository
from src.observability import get_logger, log_security_warning
from src.platform.base.errors import UnauthorizedError

logger = get_logger(__name__)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


def _detached_auth_db() -> AsyncSession | None:
    return None


async def get_current_user_id(
    request: Request = cast(Request, None),
    token: str | None = Depends(oauth2_scheme),
    db: Annotated[AsyncSession | None, Depends(_detached_auth_db)] = None,
) -> AsyncIterator[UUID]:
    """Resolve the current user ID from JWT token."""
    resolved_token = token or (request.cookies.get(AUTH_COOKIE_NAME) if request else None)
    if not resolved_token:
        log_security_warning(logger, "auth.failure", reason="missing_token")
        raise UnauthorizedError("Not authenticated", headers={"WWW-Authenticate": "Bearer"})

    payload = decode_access_token(resolved_token)
    if not payload:
        log_security_warning(logger, "auth.failure", reason="invalid_token")
        raise UnauthorizedError("Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})

    user_id_str = payload.get("sub")
    if not user_id_str:
        log_security_warning(logger, "auth.failure", reason="missing_subject")
        raise UnauthorizedError("Token missing subject", headers={"WWW-Authenticate": "Bearer"})

    try:
        user_uuid = UUID(user_id_str)
    except ValueError as exc:
        log_security_warning(logger, "auth.failure", reason="invalid_subject")
        raise UnauthorizedError("Invalid user ID format in token", headers={"WWW-Authenticate": "Bearer"}) from exc

    # Reuse the request's already-open DB session when available so authenticated endpoints
    # avoid a second pool checkout and pool_pre_ping; fall back to a short session for streams.
    reusable_db = (
        db
        if db is not None
        else (getattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, None) if request is not None else None)
    )
    if reusable_db is not None:
        user_exists = await SqlUserRepository(reusable_db).exists(user_uuid)
    else:
        async with get_session_maker()() as auth_db:
            user_exists = await SqlUserRepository(auth_db).exists(user_uuid)
            await auth_db.rollback()
    if not user_exists:
        log_security_warning(logger, "auth.failure", reason="user_not_found", user_id=user_uuid)
        raise UnauthorizedError("User not found", headers={"WWW-Authenticate": "Bearer"})

    with bind_authenticated_user_context(user_uuid):
        yield user_uuid
