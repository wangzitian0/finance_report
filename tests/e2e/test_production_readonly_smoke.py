from __future__ import annotations

import asyncio
import os
import re

import httpx
import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import e2e_tls_verify
from tests.e2e.conftest import (
    _BENIGN_BROWSER_NOISE,
    TestConfig,
    discover_readonly_main_routes,
    is_strict_or_ci,
)

READONLY_TAB_SUBVIEWS: tuple[str, ...] = (
    "/reports?tab=balance-sheet",
    "/reports?tab=income-statement",
    "/reports?tab=cash-flow",
    "/reports?tab=package",
    "/reconciliation?tab=unmatched",
    "/settings?tab=accounts",
)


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

    # Attach error listeners only after login succeeds so pre-login 401 probes never false-fail.
    http_errors: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    def _on_response(resp) -> None:
        if resp.url.startswith(app_url) and "/cdn-cgi/" not in resp.url and resp.status >= 400:
            http_errors.append(f"{resp.request.method} {resp.url} -> HTTP {resp.status}")

    def _on_console(msg) -> None:
        msg_type = msg.type() if callable(getattr(msg, "type", None)) else getattr(msg, "type", None)
        if msg_type == "error":
            text = str(msg.text() if callable(getattr(msg, "text", None)) else getattr(msg, "text", ""))
            if not any(noise in text for noise in _BENIGN_BROWSER_NOISE):
                console_errors.append(text)

    def _on_pageerror(exc) -> None:
        text = str(exc)
        if not any(noise in text for noise in _BENIGN_BROWSER_NOISE):
            page_errors.append(text)

    page.on("response", _on_response)
    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)

    static_routes = discover_readonly_main_routes()
    assert len(static_routes) >= 10, static_routes
    routes_to_visit = [*static_routes, *READONLY_TAB_SUBVIEWS]
    for route in routes_to_visit:
        resp = await page.goto(f"{app_url}{route}", wait_until="networkidle")
        assert resp is not None, f"navigation to {route} returned no response"
        assert resp.status < 400, f"route {route} returned HTTP {resp.status}"
        await expect(page).not_to_have_url(re.compile(r"/login"))

    assert not http_errors, f"same-origin >=400 response(s) during authenticated walk: {http_errors}"
    assert not console_errors, f"console.error(s) during authenticated walk: {console_errors}"
    assert not page_errors, f"uncaught page error(s) during authenticated walk: {page_errors}"
