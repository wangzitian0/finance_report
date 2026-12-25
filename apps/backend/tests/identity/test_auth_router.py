from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import Request, Response
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.identity import create_access_token, get_current_user_id, hash_password
from src.identity.extension.sql import User
from src.platform import UnauthorizedError, ValidationFailedError, get_client_ip
from src.routers import auth as auth_router
from tests._support.log_capture import current_log_context
from tests.factories import UserFactory


async def test_register_success(public_client):
    resp = await public_client.post(
        "/auth/register", json={"email": "newuser@example.com", "password": "password123", "name": "New User"}
    )
    data = resp.json()
    assert resp.status_code == 201 and (data["email"], data["name"], data["token_type"]) == (
        "newuser@example.com",
        "New User",
        "bearer",
    )
    assert "id" in data and "access_token" in data and resp.cookies.get("finance_access_token")


@pytest.mark.parametrize("attempt_email", ["existing@example.com", "Existing@Example.COM"])
async def test_register_duplicate_email_rejected(db: AsyncSession, public_client, attempt_email: str):
    await UserFactory.create_async(db, email="existing@example.com", hashed_password=hash_password("password123"))
    await db.commit()
    resp = await public_client.post("/auth/register", json={"email": attempt_email, "password": "password123"})
    assert resp.status_code == 400 and resp.json()["detail"] == "Email already registered"


@pytest.mark.parametrize("login_email", ["loginuser@example.com", "LOGINUSER@EXAMPLE.COM"])
async def test_login_success_exact_and_normalized_email(db: AsyncSession, public_client, login_email: str):
    user = await UserFactory.create_async(
        db, email="loginuser@example.com", hashed_password=hash_password("secretpassword")
    )
    await db.commit()
    resp = await public_client.post("/auth/login", json={"email": login_email, "password": "secretpassword"})
    data = resp.json()
    assert resp.status_code == 200 and (data["email"], data["id"], data["token_type"]) == (
        "loginuser@example.com",
        str(user.id),
        "bearer",
    )
    assert "access_token" in data and resp.cookies.get("finance_access_token")


@pytest.mark.parametrize(
    ("email", "password", "seed_user"),
    [("wrongpass@example.com", "wrongpassword", True), ("ghost@example.com", "password123", False)],
)
async def test_login_rejects_invalid_credentials(
    db: AsyncSession, public_client, email: str, password: str, seed_user: bool
):
    if seed_user:
        await UserFactory.create_async(db, email="wrongpass@example.com", hashed_password=hash_password("correctpass"))
        await db.commit()
    resp = await public_client.post("/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 401 and (not seed_user or resp.json()["detail"] == "Invalid email or password")


async def test_get_me_bearer_cookie_and_missing_user(client, public_client, test_user):
    resp = await client.get("/auth/me")
    assert resp.status_code == 200 and (resp.json()["id"], resp.json()["email"]) == (str(test_user.id), test_user.email)
    public_client.cookies.set("finance_access_token", create_access_token(data={"sub": str(test_user.id)}))
    cookie_resp = await public_client.get("/auth/me")
    assert cookie_resp.status_code == 200 and cookie_resp.json()["id"] == str(test_user.id)
    missing_resp = await public_client.get(
        "/auth/me",
        headers={
            "Authorization": f"Bearer {create_access_token(data={'sub': '00000000-0000-0000-0000-000000000000'})}"
        },
    )
    assert missing_resp.status_code == 401 and missing_resp.json()["detail"] == "User not found"


async def test_register_integrity_error_race_condition(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    @asynccontextmanager
    async def _nested():
        yield

    fake_db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
        add=lambda _obj: None,
        begin_nested=_nested,
        flush=AsyncMock(side_effect=IntegrityError("x", {}, Exception("dup"))),
        refresh=AsyncMock(),
    )
    monkeypatch.setattr(auth_router, "_check_rate_limit", AsyncMock())
    monkeypatch.setattr(auth_router.register_rate_limiter, "reset_async", AsyncMock())
    monkeypatch.setattr(auth_router, "hash_password", lambda _password: "hashed")
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1234)})
    payload = auth_router.RegisterRequest(email="race@example.com", password="password123", name="Race User")
    with pytest.raises(ValidationFailedError) as exc_info:
        await auth_router.register(request=request, response=Response(), data=payload, db=fake_db)
    assert (exc_info.value.status_code, exc_info.value.detail) == (400, "Email already registered")


async def test_browser_logout_expires_cookie(public_client):
    public_client.base_url = public_client.base_url.copy_with(scheme="https")
    payload = {"email": "logout@example.com", "password": "SyntheticLogout123!"}
    registered = await public_client.post("/auth/register", json=payload)
    assert registered.status_code == 201 and (await public_client.get("/auth/me")).status_code == 200
    token = registered.json()["access_token"]

    logged_out = await public_client.post("/auth/logout")
    cookie = logged_out.headers["set-cookie"].lower()
    assert (logged_out.status_code, logged_out.content) == (204, b"")
    assert all(part in cookie for part in ("max-age=0", "path=/", "httponly", "samesite=lax"))
    assert public_client.cookies.get("finance_access_token") is None
    assert (await public_client.get("/auth/me")).status_code == 401
    assert (await public_client.post("/auth/logout")).status_code == 204
    assert (await public_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})).status_code == 200
    assert (await public_client.post("/auth/login", json=payload)).status_code == 200
    assert (await public_client.get("/auth/me")).status_code == 200


async def test_soft_deleted_user_email_can_reregister(db: AsyncSession, public_client) -> None:
    db.add(User(email="reclaim@example.com", hashed_password=hash_password("oldpassword123"), is_deleted=True))
    await db.commit()
    resp = await public_client.post(
        "/auth/register", json={"email": "Reclaim@Example.com", "password": "newpassword123", "name": "Reclaimed"}
    )
    assert resp.status_code == 201 and resp.json()["email"] == "reclaim@example.com"
    dup_resp = await public_client.post(
        "/auth/register", json={"email": "reclaim@example.com", "password": "anotherpassword123"}
    )
    assert dup_resp.status_code == 400 and dup_resp.json()["detail"] == "Email already registered"


def test_get_client_ip_uses_rightmost_forwarded_ip_and_shares_helper(monkeypatch) -> None:
    import src.config
    import src.main as main_module

    assert not hasattr(auth_router, "TRUST_PROXY")
    assert auth_router._get_client_ip is get_client_ip and main_module.get_client_ip is get_client_ip
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [(b"x-forwarded-for", b"1.2.3.4, 198.51.100.77")],
            "client": ("10.0.0.1", 12345),
        }
    )
    for trust_proxy, expected_ip in ((False, "10.0.0.1"), (True, "198.51.100.77")):
        monkeypatch.setattr(src.config.settings, "trust_proxy", trust_proxy)
        assert get_client_ip(request, trust_proxy=trust_proxy) == expected_ip
        assert auth_router._get_client_ip(request) == expected_ip


async def test_register_and_login_offload_bcrypt_to_worker_thread(db: AsyncSession, monkeypatch) -> None:
    """Verify password hashing and verification run outside the event-loop thread."""
    import threading

    from src.identity import LoginRequest, RegisterRequest

    main_thread_id = threading.get_ident()
    hash_thread_ids: list[int] = []
    verify_thread_ids: list[int] = []
    orig_hash = auth_router.hash_password
    orig_verify = auth_router.verify_password

    def spy_hash(password: str) -> str:
        hash_thread_ids.append(threading.get_ident())
        return orig_hash(password)

    def spy_verify(plain: str, hashed: str) -> bool:
        verify_thread_ids.append(threading.get_ident())
        return orig_verify(plain, hashed)

    monkeypatch.setattr(auth_router, "hash_password", spy_hash)
    monkeypatch.setattr(auth_router, "verify_password", spy_verify)

    reg_req = Request(
        {"type": "http", "method": "POST", "path": "/auth/test", "headers": [], "client": ("192.168.1.150", 12345)}
    )
    reg_payload = RegisterRequest(email="thread-check@example.com", password="secret123", name="Worker")
    registered = await auth_router.register(reg_req, Response(), reg_payload, db=db)
    await db.commit()
    login_req = Request(
        {"type": "http", "method": "POST", "path": "/auth/test", "headers": [], "client": ("192.168.1.151", 12345)}
    )
    logged_in = await auth_router.login(
        login_req,
        Response(),
        LoginRequest(email="thread-check@example.com", password="secret123"),
        db=db,
    )
    assert (registered.email, logged_in.email) == ("thread-check@example.com", "thread-check@example.com")
    assert hash_thread_ids and all(tid != main_thread_id for tid in hash_thread_ids)
    assert verify_thread_ids and all(tid != main_thread_id for tid in verify_thread_ids)


@pytest.mark.parametrize(
    ("payload", "detail_substr"),
    [({"not_sub": "val"}, "missing subject"), ({"sub": "not-a-uuid"}, "invalid user id format")],
)
async def test_auth_coverage_errors(client, payload: dict, detail_substr: str) -> None:
    resp = await client.get("/auth/me", headers={"Authorization": f"Bearer {create_access_token(data=payload)}"})
    assert resp.status_code == 401 and detail_substr in resp.json()["detail"].lower()


async def test_soft_deleted_user_jwt_rejected_401(db: AsyncSession, public_client) -> None:
    deleted_user = await UserFactory.create_async(
        db, email="deleted-jwt@example.com", hashed_password=hash_password("pass1234"), is_deleted=True
    )
    active_user = await UserFactory.create_async(
        db, email="to-soft-delete@example.com", hashed_password=hash_password("pass1234"), is_deleted=False
    )
    await db.commit()

    deleted_token = create_access_token(data={"sub": str(deleted_user.id)})
    bearer_resp = await public_client.get("/auth/me", headers={"Authorization": f"Bearer {deleted_token}"})
    assert bearer_resp.status_code == 401 and bearer_resp.json()["detail"] == "User not found"

    public_client.cookies.set("finance_access_token", deleted_token)
    cookie_resp = await public_client.get("/accounts")
    public_client.cookies.clear()
    assert cookie_resp.status_code == 401 and cookie_resp.json()["detail"] == "User not found"

    active_token = create_access_token(data={"sub": str(active_user.id)})
    assert (await public_client.get("/auth/me", headers={"Authorization": f"Bearer {active_token}"})).status_code == 200
    active_user.is_deleted = True
    await db.commit()
    revoked_resp = await public_client.get("/auth/me", headers={"Authorization": f"Bearer {active_token}"})
    assert revoked_resp.status_code == 401 and revoked_resp.json()["detail"] == "User not found"


async def test_jwt_tampered_and_algorithm_attack_tokens_rejected(public_client, test_user: User) -> None:
    import base64
    import json
    from datetime import UTC, datetime, timedelta

    import jwt

    import src.config
    from src.identity import decode_access_token

    exp_ts = int((datetime.now(UTC) + timedelta(minutes=30)).timestamp())
    claims = {"sub": str(test_user.id), "exp": exp_ts}

    def _b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    none_alg_token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}."
    hs384_token = jwt.encode(claims, src.config.settings.secret_key, algorithm="HS384")
    rs256_confused_token = f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(claims)}.ZmFrZXNpZw"
    wrong_secret_token = jwt.encode(claims, "wrong-secret-key-at-least-32-bytes-long", algorithm="HS256")
    valid_parts = create_access_token(data={"sub": str(test_user.id)}).split(".")
    tampered_payload_token = (
        f"{valid_parts[0]}.{_b64({'sub': '00000000-0000-0000-0000-000000000001', 'exp': exp_ts})}.{valid_parts[2]}"
    )

    for attack_token in (
        none_alg_token,
        hs384_token,
        rs256_confused_token,
        wrong_secret_token,
        tampered_payload_token,
    ):
        assert decode_access_token(attack_token) is None
        resp = await public_client.get("/auth/me", headers={"Authorization": f"Bearer {attack_token}"})
        assert resp.status_code == 401 and resp.json()["detail"] == "Could not validate credentials"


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
    token = create_access_token(data={"sub": str(test_user.id)})
    gen = get_current_user_id(token=token, db=db)
    try:
        assert await anext(gen) == test_user.id
        assert current_log_context()["user_id"] == str(test_user.id)
    finally:
        await gen.aclose()
    assert "user_id" not in current_log_context()

    missing_token = create_access_token(data={"sub": str(uuid4())})
    missing_gen = get_current_user_id(token=missing_token, db=db)
    with pytest.raises(UnauthorizedError, match="User not found"):
        await anext(missing_gen)
    await missing_gen.aclose()


@pytest.mark.no_db
async def test_check_rate_limit_enforces_429_and_logs_route_path(monkeypatch) -> None:
    from starlette.requests import Request

    from src.platform import RateLimitConfig, RateLimiter, TooManyRequestsError
    from src.routers import auth as auth_module

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(auth_module, "log_security_warning", lambda *args, **kwargs: calls.append(kwargs))
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=60, block_seconds=300))
    request = Request(
        {"type": "http", "method": "POST", "path": "/auth/test", "headers": [], "client": ("10.0.0.100", 12345)}
    )
    await auth_module._check_rate_limit(request, limiter, "Rate limited")
    with pytest.raises(TooManyRequestsError) as exc_info:
        await auth_module._check_rate_limit(request, limiter, "Rate limited")
    assert exc_info.value.status_code == 429 and "Rate limited" in str(exc_info.value.detail)
    assert "Retry-After" in exc_info.value.headers and calls[-1]["path"] == "/auth/test"
    for env in ("development", "dev", "local", "local_dev", "test", "testing", "local_test", "ci", "github_ci"):
        monkeypatch.setattr("src.config.settings.environment", env, raising=False)
        assert auth_module._uses_secure_auth_cookie() is False
    for env in ("staging", "preview", "branch-main", "production", "prod", "unknown"):
        monkeypatch.setattr("src.config.settings.environment", env, raising=False)
        assert auth_module._uses_secure_auth_cookie() is True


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


async def test_get_db_shares_session_with_get_current_user_id(db: AsyncSession, test_user, monkeypatch) -> None:
    import src.database as database_mod
    import src.identity.extension.auth as auth_mod

    checkouts = 0
    real_maker = database_mod.get_session_maker()

    def counting_maker():
        nonlocal checkouts
        checkouts += 1
        return real_maker()

    monkeypatch.setattr(database_mod, "get_session_maker", lambda: counting_maker)
    monkeypatch.setattr(auth_mod, "get_session_maker", lambda: counting_maker)
    request = Request({"type": "http", "method": "GET", "path": "/accounts", "headers": [], "client": ("127.0.0.1", 1)})
    token = create_access_token(data={"sub": str(test_user.id)})

    gen = database_mod.get_db(request)
    await anext(gen)
    user_gen = get_current_user_id(request=request, token=token, db=None)
    try:
        resolved = await anext(user_gen)
    finally:
        await user_gen.aclose()
        await gen.aclose()

    assert resolved == test_user.id
    assert checkouts == 1
    assert getattr(request.state, database_mod.AUTH_REUSABLE_DB_STATE_KEY) is None

    ro_gen = database_mod.get_db_readonly(request)
    await anext(ro_gen)
    missing = create_access_token(data={"sub": str(uuid4())})
    missing_gen = get_current_user_id(request=request, token=missing, db=None)
    try:
        with pytest.raises(UnauthorizedError, match="User not found"):
            await anext(missing_gen)
    finally:
        await missing_gen.aclose()
        await ro_gen.aclose()
    assert checkouts == 2
