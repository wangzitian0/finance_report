"""Authentication API router (the identity HTTP delivery edge)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request, Response, status

import src.config
from src.deps import DbSession, ReadCtx, ReadDbSession
from src.identity import (
    AUTH_COOKIE_NAME,
    AuthResponse,
    LoginRequest,
    RegisterRequest,
    SqlUserRepository,
    auth_rate_limiter,
    bind_authenticated_user_context,
    create_access_token,
    hash_password,
    normalize_email,
    oauth2_scheme,
    register_rate_limiter,
    register_user,
    verify_password,
)
from src.observability import get_logger, log_security_warning, record_rate_limit_rejected
from src.platform import (
    RateLimiter,
    ResourceNotFoundError,
    TooManyRequestsError,
    UnauthorizedError,
    get_client_ip,
)
from src.runtime import resolve_tier_or_production

router = APIRouter(prefix="/auth", tags=["auth"])
logger = get_logger(__name__)

_get_client_ip = get_client_ip


def _uses_secure_auth_cookie() -> bool:
    return resolve_tier_or_production(str(src.config.settings.environment)) not in src.config.LOCAL_TIERS


async def _check_rate_limit(request: Request, limiter: RateLimiter, error_msg: str) -> None:
    """Check rate limit and raise TooManyRequestsError if exceeded."""
    client_ip = _get_client_ip(request)
    allowed, retry_after = await limiter.is_allowed_async(client_ip)
    if not allowed:
        record_rate_limit_rejected(scope="auth_route")
        log_security_warning(
            logger,
            "rate_limit.rejected",
            reason="auth_route_rate_limit",
            client_ip=client_ip,
            path=request.url.path,
            retry_after=retry_after,
        )
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        raise TooManyRequestsError(error_msg, headers=headers)


def _set_auth_cookie(response: Response, access_token: str) -> None:
    """Set the HttpOnly access token cookie used by browser clients."""
    settings = src.config.settings
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=access_token,
        max_age=settings.access_token_expire_minutes * 60,
        httponly=True,
        secure=_uses_secure_auth_cookie(),
        samesite="lax",
        path="/",
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    """End this browser's session without revoking independently held JWTs."""
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=_uses_secure_auth_cookie(),
        samesite="lax",
    )


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    response: Response,
    data: RegisterRequest,
    db: DbSession,
) -> AuthResponse:
    """Register a new user with email and password."""
    # SECURITY: Rate limit registration to prevent abuse
    await _check_rate_limit(
        request,
        register_rate_limiter,
        "Too many registration attempts. Please try again later.",
    )

    user = await register_user(
        db,
        email=str(data.email),
        name=data.name,
        password=data.password,
        password_hasher=hash_password,
    )

    # Reset registration rate limit on success
    await register_rate_limiter.reset_async(_get_client_ip(request))

    access_token = create_access_token(data={"sub": str(user.id)})
    _set_auth_cookie(response, access_token)

    return AuthResponse(
        id=user.id,
        email=user.email,
        name=user.name,
        created_at=user.created_at,
        access_token=access_token,
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    request: Request,
    response: Response,
    data: LoginRequest,
    db: ReadDbSession,
) -> AuthResponse:
    """Login with email and password."""
    # SECURITY: Rate limit login attempts to prevent brute-force attacks
    await _check_rate_limit(
        request,
        auth_rate_limiter,
        "Too many login attempts. Please try again later.",
    )

    normalized_email = normalize_email(str(data.email))
    user = await SqlUserRepository(db).get_by_normalized_email(normalized_email)

    if user is None or not await asyncio.to_thread(verify_password, data.password, user.hashed_password):
        log_security_warning(
            logger,
            "auth.failure",
            reason="invalid_login",
            client_ip=_get_client_ip(request),
        )
        raise UnauthorizedError("Invalid email or password")

    with bind_authenticated_user_context(user.id):
        logger.info(
            "Successful login",
            user_id=str(user.id),
            client_ip=_get_client_ip(request),
        )

        # Reset rate limit on successful login
        await auth_rate_limiter.reset_async(_get_client_ip(request))

        access_token = create_access_token(data={"sub": str(user.id)})
        _set_auth_cookie(response, access_token)

        return AuthResponse(
            id=user.id,
            email=user.email,
            name=user.name,
            created_at=user.created_at,
            access_token=access_token,
        )


@router.get("/me", response_model=AuthResponse)
async def get_me(
    token: str | None = Depends(oauth2_scheme),
    *,
    ctx: ReadCtx,
) -> AuthResponse:
    """Get current authenticated user."""
    user = await SqlUserRepository(ctx.db).get_by_id(ctx.user_id)

    if not user:
        raise ResourceNotFoundError("User not found")

    return AuthResponse(
        id=user.id,
        email=user.email,
        name=user.name,
        created_at=user.created_at,
        access_token=token or "",
    )
