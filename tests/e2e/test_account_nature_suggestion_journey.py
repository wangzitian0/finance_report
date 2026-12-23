"""#3508 in a browser: the model suggests what an existing account is, and only the person's click classifies it.

The model is the local stub of PR CI (``tests/e2e/_stub_llm.py``). The accounts carry names that no rule of the
code suggests anything for, so a pre-selected choice proves that the answer of the model reached the screen.
"""

from __future__ import annotations

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url

#: Name, account type and the nature the person expects.
_ACCOUNTS = (
    ("Car Instalment Plan", "LIABILITY", "loan"),
    ("Family Endowment Policy", "ASSET", "retirement_and_insurance"),
)


async def _natures(page: Page) -> dict[str, tuple[str | None, str | None]]:
    response = await page.request.get(get_url("/api/accounts"))
    assert response.status == 200, await response.text()
    return {item["name"]: (item["nature"], item["suggested_nature"]) for item in (await response.json())["items"]}


@pytest.mark.uc("UC-03")
@pytest.mark.e2e
@pytest.mark.product_defaults  # the user keeps AI classification on, as a new user has it
@pytest.mark.no_ledger_journey(reason="Classifies accounts; it records no transaction")
async def test_the_model_suggests_and_the_person_confirms(authenticated_page_unique: Page) -> None:
    page = authenticated_page_unique
    for name, account_type, _nature in _ACCOUNTS:
        created = await page.request.post(
            get_url("/api/accounts"), data={"name": name, "type": account_type, "currency": "SGD"}
        )
        assert created.status == 201, await created.text()
    assert await _natures(page) == {name: (None, None) for name, _type, _nature in _ACCOUNTS}

    await page.goto(get_url("/settings?tab=accounts"))
    await page.get_by_role("button", name="Review 2 accounts", exact=True).click()
    dialog = page.get_by_role("dialog", name="What are these accounts?", exact=True)
    for name, _type, _nature in _ACCOUNTS:
        await expect(dialog.get_by_label(f"What is {name}?", exact=True)).to_have_value("")

    async with page.expect_response(lambda r: r.url.endswith("/api/accounts/nature-suggestions")) as asked:
        await dialog.get_by_role("button", name="Suggest with AI", exact=True).click()
    assert (await asked.value).status == 200
    for name, _type, nature in _ACCOUNTS:
        await expect(dialog.get_by_label(f"What is {name}?", exact=True)).to_have_value(nature)
    assert await _natures(page) == {name: (None, nature) for name, _type, nature in _ACCOUNTS}

    await dialog.get_by_role("button", name="Confirm 2 accounts", exact=True).click()
    await expect(dialog).not_to_be_visible()
    assert await _natures(page) == {name: (nature, nature) for name, _type, nature in _ACCOUNTS}
    await expect(page.get_by_role("button", name="Review 2 accounts", exact=True)).not_to_be_visible()
