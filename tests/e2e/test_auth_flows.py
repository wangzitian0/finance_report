from __future__ import annotations

import re
import uuid

import httpx
import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import (
    api_url,
    e2e_tls_verify,
    get_url,
    register_e2e_user,
    release_ephemeral_e2e_user,
)
from tests.e2e.conftest import TestConfig

AUTH_LANDING_URL_PATTERN = re.compile("/(?:dashboard)?(?:[?#].*)?$")
LOGIN_URL_PATTERN = re.compile(r"/login(?:[?#].*)?$")


@pytest.mark.uc("UC-01")
@pytest.mark.e2e
@pytest.mark.no_ledger_journey(reason="Signs up, signs in and out, and reads accounts; it records no transaction")
async def test_registration_login_logout_and_tenant_isolation(page: Page) -> None:
    email = f"e2e-test-{uuid.uuid4().hex[:8]}@example.com"
    password = "TestPassword123!"
    account_name = f"Auth Proof Vault {uuid.uuid4().hex[:6]}"

    await page.goto(get_url("/login"))
    await expect(page.locator("body")).to_be_visible()
    await page.get_by_test_id("auth-mode-toggle-register").click()
    await page.get_by_label("Email Address").fill(email)
    await page.get_by_label("Password", exact=True).fill(password)
    async with page.expect_response("**/api/auth/register") as resp_info:
        await page.get_by_role("button", name="Create Account").click()
    resp = await resp_info.value
    assert resp.status in (200, 201) and {"id", "access_token"} <= set(await resp.json())
    await expect(page).to_have_url(AUTH_LANDING_URL_PATTERN, timeout=10000)
    await expect(page.get_by_role("button", name="Logout")).to_be_visible(timeout=10000)

    create_acc = await page.request.post(
        get_url("/api/accounts"),
        data={"name": account_name, "type": "ASSET", "currency": "SGD"},
    )
    assert create_acc.status == 201, await create_acc.text()
    account_id = (await create_acc.json())["id"]

    # Logout clears browser session and blocks protected routes/pages.
    async with page.expect_response("**/api/auth/logout") as logout_info:
        await page.get_by_role("button", name="Logout").click()
    assert (await logout_info.value).status == 204
    await expect(page).to_have_url(LOGIN_URL_PATTERN, timeout=10000)
    assert (await page.request.get(get_url("/api/accounts"))).status == 401
    await page.goto(get_url("/"))
    await expect(page).to_have_url(LOGIN_URL_PATTERN, timeout=10000)

    # Wrong password is rejected with 401 and keeps user on /login.
    await page.get_by_label("Email Address").fill(email)
    await page.get_by_label("Password", exact=True).fill("WrongPassword123!")
    async with page.expect_response("**/api/auth/login") as bad_login_info:
        await page.get_by_role("button", name="Sign In").click()
    assert (await bad_login_info.value).status == 401
    await expect(page.locator('[role="alert"]:not(#__next-route-announcer__)')).to_be_visible(timeout=5000)

    # Valid login restores User A's session and User A's account data.
    await page.get_by_label("Password", exact=True).fill(password)
    async with page.expect_response("**/api/auth/login") as login_info:
        await page.get_by_role("button", name="Sign In").click()
    assert (await login_info.value).status == 200
    await expect(page).to_have_url(AUTH_LANDING_URL_PATTERN, timeout=10000)
    acc_list = await page.request.get(get_url("/api/accounts"))
    assert acc_list.status == 200
    assert any(item["id"] == account_id for item in (await acc_list.json())["items"])

    # Cross-tenant isolation: an independent user cannot list or read User A's account.
    other_user = await register_e2e_user(TestConfig.APP_URL, "e2e-auth-iso")
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {other_user.access_token}"},
            verify=e2e_tls_verify(TestConfig.APP_URL),
            timeout=15.0,
        ) as client:
            other_accounts = await client.get(api_url("/accounts", TestConfig.APP_URL))
            assert other_accounts.status_code == 200
            assert all(item["id"] != account_id for item in other_accounts.json()["items"])
            foreign_acc = await client.put(
                api_url(f"/accounts/{account_id}", TestConfig.APP_URL),
                json={"name": "Hijacked"},
            )
            assert foreign_acc.status_code == 404
    finally:
        release_ephemeral_e2e_user(other_user)
