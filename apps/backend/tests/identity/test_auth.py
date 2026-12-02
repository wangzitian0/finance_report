from __future__ import annotations

from uuid import uuid4

import pytest
import structlog
from httpx import AsyncClient
from src.identity import create_access_token, get_current_user_id
from src.platform import UnauthorizedError

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("auth_header", "expected_detail"),
    [
        (None, "Not authenticated"),
        ("Bearer invalid-token", "Could not validate credentials"),
        ("random_user", "User not found"),
    ],
)
async def test_auth_rejects_unauthenticated_requests(
    public_client: AsyncClient, auth_header: str | None, expected_detail: str
):
    headers = {}
    if auth_header == "random_user":
        headers["Authorization"] = f"Bearer {create_access_token(data={'sub': str(uuid4())})}"
    elif auth_header is not None:
        headers["Authorization"] = auth_header
    response = await public_client.get("/accounts", headers=headers)
    assert response.status_code == 401 and response.json()["detail"] == expected_detail


async def test_auth_valid_user(client: AsyncClient, test_user):
    assert (await client.get("/accounts")).status_code == 200


async def test_get_current_user_id_valid_binds_context_and_rejects_missing(db, test_user):
    structlog.contextvars.clear_contextvars()
    token = create_access_token(data={"sub": str(test_user.id)})
    assert await get_current_user_id(token=token, db=db) == test_user.id
    assert structlog.contextvars.get_contextvars()["user_id"] == str(test_user.id)

    missing_token = create_access_token(data={"sub": str(uuid4())})
    with pytest.raises(UnauthorizedError, match="User not found"):
        await get_current_user_id(token=missing_token, db=db)


@pytest.mark.no_db
async def test_check_rate_limit_enforces_429_and_logs_route_path(monkeypatch) -> None:
    from starlette.requests import Request

    import src.identity.extension.api.auth as auth_module
    from src.identity.extension.api.auth import _check_rate_limit
    from src.platform import RateLimitConfig, RateLimiter, TooManyRequestsError

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(auth_module, "log_security_warning", lambda *args, **kwargs: calls.append(kwargs))
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=60, block_seconds=300))
    request = Request(
        {"type": "http", "method": "POST", "path": "/auth/test", "headers": [], "client": ("10.0.0.100", 12345)}
    )
    await _check_rate_limit(request, limiter, "Rate limited")
    with pytest.raises(TooManyRequestsError) as exc_info:
        await _check_rate_limit(request, limiter, "Rate limited")
    assert exc_info.value.status_code == 429 and "Rate limited" in str(exc_info.value.detail)
    assert "Retry-After" in exc_info.value.headers and calls[-1]["path"] == "/auth/test"


@pytest.mark.no_db
async def test_password_and_jwt_token_lifecycle() -> None:
    from datetime import timedelta

    from src.identity import (
        create_access_token,
        decode_access_token,
        hash_password,
        normalize_email,
        verify_password,
    )

    assert normalize_email("  User@Example.COM ") == "user@example.com"
    hashed = hash_password("S3cure!Pass")
    assert verify_password("S3cure!Pass", hashed)
    assert not verify_password("Wrong!Pass", hashed)
    token = create_access_token({"sub": "user789", "role": "admin"})
    payload = decode_access_token(token)
    assert payload is not None and payload["sub"] == "user789"
    expired = create_access_token({"sub": "expired"}, timedelta(seconds=-1))
    assert decode_access_token(expired) is None
    assert decode_access_token("not.a.valid.jwt.token") is None
    assert decode_access_token("") is None
    assert decode_access_token(None) is None
