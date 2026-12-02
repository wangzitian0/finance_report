from __future__ import annotations

import re
import uuid

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url

AUTH_LANDING_URL_PATTERN = re.compile("/(?:dashboard)?(?:[?#].*)?$")


@pytest.mark.e2e
async def test_registration_flow(page: Page) -> None:
    await page.goto(get_url("/login"))
    await expect(page.locator("body")).to_be_visible()
    await page.get_by_role("button", name="Register").first.click()
    await page.get_by_label("Email Address").fill(
        f"e2e-test-{uuid.uuid4().hex[:8]}@example.com"
    )
    await page.get_by_label("Password", exact=True).fill("TestPassword123!")
    async with page.expect_response("**/api/auth/register") as resp_info:
        await page.get_by_role("button", name="Create Account").click()
    resp = await resp_info.value
    assert resp.status in (200, 201) and {"id", "access_token"} <= set(
        await resp.json()
    )
    await expect(page).to_have_url(AUTH_LANDING_URL_PATTERN, timeout=10000)
    await expect(page.get_by_role("button", name="Logout")).to_be_visible(timeout=10000)
