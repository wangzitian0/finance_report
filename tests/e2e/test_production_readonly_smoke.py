from __future__ import annotations

import asyncio
import os
import re

import httpx
import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import e2e_tls_verify
from tests.e2e.conftest import ROOT, TestConfig, is_strict_or_ci


def _discover_readonly_main_routes() -> tuple[str, ...]:
    """Discover every static authenticated page route under ``apps/frontend/src/app/(main)``."""
    app_main_dir = ROOT / "apps" / "frontend" / "src" / "app" / "(main)"
    routes: list[str] = []
    for page_file in sorted(app_main_dir.rglob("page.tsx")):
        rel_parts = page_file.relative_to(app_main_dir).parts[:-1]
        if any("[" in part for part in rel_parts):
            continue
        visible_parts = [
            part
            for part in rel_parts
            if not (part.startswith("(") and part.endswith(")"))
        ]
        routes.append("/" if not visible_parts else "/" + "/".join(visible_parts))
    return tuple(sorted(set(routes)))


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.prod_safe
async def test_production_public_runtime_contract() -> None:
    app_url = TestConfig.APP_URL.rstrip("/")
    async with httpx.AsyncClient(
        verify=e2e_tls_verify(app_url), timeout=15.0
    ) as client:
        health = await client.get(f"{app_url}/api/health")
        assert health.status_code == 200, health.text
        payload = health.json()
        assert payload.get("status") == "healthy" and payload.get("git_sha")
        checks = payload.get("checks")
        assert isinstance(checks, dict) and checks
        failing = {
            name: entry
            for name, entry in checks.items()
            if not (isinstance(entry, dict) and entry.get("ok") is True)
        }
        assert failing == {}, f"Required health checks failed: {failing}"
        protected = await client.get(f"{app_url}/api/statements")
        if protected.status_code == 429:
            retry_after = min(float(protected.headers.get("Retry-After", "1")), 5.0)
            await asyncio.sleep(max(retry_after, 0.5))
            protected = await client.get(f"{app_url}/api/statements")
        assert protected.status_code == 401, (
            f"Protected API returned {protected.status_code}: {protected.text}"
        )


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.prod_safe
async def test_production_browser_readonly_shell(page: Page) -> None:
    app_url = TestConfig.APP_URL.rstrip("/")
    page_errors: list[str] = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    response = await page.goto(app_url, wait_until="domcontentloaded")
    assert response is not None, "navigation to / returned no response"
    assert response.status < 500, f"app root returned a server error: {response.status}"
    await expect(page).to_have_url(re.compile(r"/(login)?$"), timeout=15000)
    await page.goto(f"{app_url}/login", wait_until="domcontentloaded")
    await expect(page.locator("input[type='email']")).to_be_visible(timeout=10000)
    await expect(page.locator("input[type='password']")).to_be_visible(timeout=10000)
    await page.goto(f"{app_url}/reports", wait_until="domcontentloaded")
    await expect(page).to_have_url(re.compile(r"/login"), timeout=15000)
    assert not page_errors, f"uncaught page error(s) during load: {page_errors}"


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.prod_safe
async def test_production_authenticated_readonly_when_configured(
    page: Page,
) -> None:
    email, password = os.getenv("PROD_SMOKE_EMAIL"), os.getenv("PROD_SMOKE_PASSWORD")
    if not email or not password:
        if is_strict_or_ci() and TestConfig.TEST_ENV == "production":
            pytest.fail(
                "PROD_SMOKE_EMAIL and PROD_SMOKE_PASSWORD must be configured for production smoke"
            )
        pytest.skip("PROD_SMOKE_EMAIL/PROD_SMOKE_PASSWORD not configured")
    page_errors: list[str] = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    app_url = TestConfig.APP_URL.rstrip("/")
    await page.goto(f"{app_url}/login", wait_until="networkidle")
    await page.locator("input[type='email']").fill(email)
    await page.locator("input[type='password']").fill(password)
    await page.locator("button[type='submit']").click()
    await expect(page).to_have_url(re.compile(r"^https?://[^/]+/?$"), timeout=15000)
    await expect(page.get_by_role("group", name="Report dimensions")).to_be_visible(
        timeout=15000
    )
    await expect(
        page.get_by_role("region", name="Three-statement cockpit")
    ).to_be_visible(timeout=15000)
    secondary_routes = [r for r in _discover_readonly_main_routes() if r != "/"]
    assert len(secondary_routes) >= 6, secondary_routes
    for route in secondary_routes:
        resp = await page.goto(f"{app_url}{route}", wait_until="domcontentloaded")
        assert resp is not None, f"navigation to {route} returned no response"
        assert resp.status < 400, f"route {route} returned HTTP {resp.status}"
        await expect(page).not_to_have_url(re.compile(r"/login"))
    assert not page_errors, (
        f"uncaught page error(s) during authenticated walk: {page_errors}"
    )
