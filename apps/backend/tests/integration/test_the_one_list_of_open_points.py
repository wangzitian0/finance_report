"""One list says what is open: GET /book/open. The package shows the same list, and no point stops it."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _bank_csv, _get, _post_entry, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

QUARTER = "start_date=2026-01-01&end_date=2026-03-31&as_of_date=2026-03-31&currency=SGD"


async def test_a_household_reads_what_is_open_in_one_list(client: AsyncClient, model_names_rows) -> None:
    """A month without a file, then the payers with the most money first, then the account nobody can tell.

    The flat was typed in and no file prints an opening balance for it: nothing asks for one.
    """
    model_names_rows({"PAY ACME": "SALARY"})
    january = _bank_csv(
        "2026-01-01",
        "2026-01-31",
        "1000.00",
        "1870.00",
        [
            ("2026-01-05", "PAY ACME", "", "1000.00"),
            ("2026-01-09", "QR 7F3K", "40.00", ""),
            ("2026-01-12", "XK 4471", "90.00", ""),
        ],
    )
    march = _bank_csv("2026-03-01", "2026-03-31", "1500.00", "2500.00", [("2026-03-05", "PAY ACME", "", "1000.00")])
    await _upload(client, "january.csv", january, "DBS")
    await _upload(client, "march.csv", march, "DBS")
    [bank] = [of for of in (await _get(client, "/accounts"))["items"] if of["type"] == "ASSET"]
    flat = await _account(client, "Flat", "ASSET")
    own_money = await _account(client, "Own money", "EQUITY")
    await _post_entry(client, "2026-01-15", flat, own_money, "500000.00")

    found = await _get(client, "/book/open")

    assert [(point["kind"], point["says"], point["href"], point["amount"]) for point in found["items"]] == [
        ("file", f"{bank['name']}: no file covers 2026-02.", "/upload?month=2026-02", "370.00"),
        ("payer", "XK 4471: SGD 90.00 paid, and no file says what for.", "/audit?tab=needs-you#payers", "90.00"),
        ("payer", "QR 7F3K: SGD 40.00 paid, and no file says what for.", "/audit?tab=needs-you#payers", "40.00"),
        ("account", "Say what kind of account Flat is.", "/settings?tab=accounts", None),
    ]
    assert found["total"] == 4

    package = await _get(client, f"/reports/package?{QUARTER}")
    assert (package["readiness"]["state"], package["readiness"]["blockers"]) == ("ready", [])
    assert package["readiness"]["open_points"] == found["items"]

    frozen = await client.post(
        "/reports/package/snapshots", json={"start_date": "2026-01-01", "end_date": "2026-03-31"}
    )
    assert frozen.status_code == 200, frozen.text
    stored = await _get(client, f"/reports/package/snapshots/{frozen.json()['id']}")
    assert stored["document"]["readiness"]["open_points"] == found["items"]
