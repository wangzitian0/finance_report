"""HTTP runtime surface smoke checks replacing the legacy bash probe (#3428)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.e2e._journey_helpers import e2e_tls_verify
from tests.e2e.conftest import TestConfig

SURFACE_SSR_ROUTES: tuple[str, ...] = (
    "/",
    "/settings",
    "/journal",
    "/upload",
    "/reports",
    "/api/docs",
    "/reconciliation",
    "/login",
)


def _entry_ok(entry: object) -> bool:
    return isinstance(entry, dict) and entry.get("ok") is True


def _is_non_prod_environment(environment: str) -> bool:
    return environment.strip().lower() not in {"", "prod", "production"}


async def verify_health_dependencies_and_cors(
    client: httpx.AsyncClient,
    app_url: str,
    *,
    environment: str,
) -> None:
    """Verify nested /api/health dependencies (including staging market_data) and CORS preflight."""
    base = app_url.rstrip("/")
    health_resp = await client.get(f"{base}/api/health")
    assert health_resp.status_code == 200, (
        f"/api/health returned {health_resp.status_code}: {health_resp.text[:300]}"
    )
    payload = health_resp.json()
    assert isinstance(payload, dict) and payload.get("status") == "healthy", (
        f"unhealthy payload: status={payload.get('status') if isinstance(payload, dict) else type(payload).__name__}"
    )
    checks = payload.get("checks")
    assert isinstance(checks, dict) and checks, "health response contains no checks"

    for mandatory in ("database", "object_storage"):
        assert _entry_ok(checks.get(mandatory)), (
            f"mandatory check {mandatory!r} not present or failed: {checks.get(mandatory)!r}"
        )
    for name, entry in checks.items():
        if isinstance(entry, dict) and entry.get("required", True) is True:
            assert _entry_ok(entry), f"required check {name!r} failed: {entry!r}"

    if environment.strip().lower() == "staging":
        advisory = payload.get("advisory_checks")
        advisory_map = advisory if isinstance(advisory, dict) else {}
        md = checks.get("market_data") or advisory_map.get("market_data")
        assert _entry_ok(md), f"staging market_data check not present or failed: {md!r}"

    cors_resp = await client.options(
        f"{base}/api/health",
        headers={
            "Origin": base,
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" in {k.lower() for k in cors_resp.headers}, (
        f"CORS Access-Control-Allow-Origin header missing for Origin={base}"
    )


async def verify_routes_and_auth_contract(
    client: httpx.AsyncClient,
    app_url: str,
    *,
    environment: str,
) -> None:
    """Verify core SSR routes, unauthenticated API protection, and safe non-prod POST contract."""
    base = app_url.rstrip("/")
    for route in SURFACE_SSR_ROUTES:
        resp = await client.get(f"{base}{route}")
        assert 200 <= resp.status_code < 400, (
            f"route {route} returned HTTP {resp.status_code}"
        )

    protected = await client.get(f"{base}/api/statements")
    if protected.status_code == 429:
        retry_after = min(float(protected.headers.get("Retry-After", "1")), 2.0)
        await asyncio.sleep(max(retry_after, 0.1))
        protected = await client.get(f"{base}/api/statements")
    assert protected.status_code in {401, 429}, (
        f"protected endpoint /api/statements returned {protected.status_code} (expected 401 or 429)"
    )

    if _is_non_prod_environment(environment):
        login_resp = await client.post(
            f"{base}/api/auth/login",
            json={
                "email": "smoke-probe@example.com",
                "password": "invalid-smoke-password",
            },
        )
        assert login_resp.status_code in {401, 429}, (
            f"non-prod POST /api/auth/login returned HTTP {login_resp.status_code}"
        )
        body = login_resp.json()
        assert isinstance(body, dict) and ("detail" in body or "error_id" in body), (
            f"unexpected JSON body from POST /api/auth/login: {body!r}"
        )


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.prod_safe
@pytest.mark.no_ledger_journey(
    reason="Reads health and CORS headers without signing in", no_user=True
)
async def test_runtime_surface_health_dependencies_and_cors() -> None:
    app_url = TestConfig.APP_URL.rstrip("/")
    async with httpx.AsyncClient(
        verify=e2e_tls_verify(app_url), timeout=15.0
    ) as client:
        await verify_health_dependencies_and_cors(
            client, app_url, environment=TestConfig.TEST_ENV
        )


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.prod_safe
@pytest.mark.no_ledger_journey(
    reason="Reads public routes and checks that a wrong login is refused", no_user=True
)
async def test_runtime_surface_routes_and_auth_contract() -> None:
    app_url = TestConfig.APP_URL.rstrip("/")
    async with httpx.AsyncClient(
        verify=e2e_tls_verify(app_url), timeout=15.0
    ) as client:
        await verify_routes_and_auth_contract(
            client, app_url, environment=TestConfig.TEST_ENV
        )
