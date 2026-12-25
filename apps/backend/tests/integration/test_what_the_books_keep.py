"""Journeys over what a person enters or keeps: a typed value, an opening balance, the runs of a file, a package.

Every expected amount is worked out by hand from what the journey sends in.
"""

import csv
import io
import json
import zipfile
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient

from src.extraction import wait_for_parse_tasks

pytestmark = pytest.mark.integration

_BANK_HEADER = (
    "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,"
    "Statement Closing Balance,Date,Description,Debit Amount,Credit Amount\n"
)


async def _get(client: AsyncClient, url: str) -> Any:
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


async def _account(client: AsyncClient, name: str, account_type: str, **more: str) -> str:
    body = {"name": name, "type": account_type, "currency": "SGD", **more}
    response = await client.post("/accounts", json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _property(client: AsyncClient, day: str, value: str) -> None:
    response = await client.post(
        "/pricing/manual-valuations",
        json={
            "component_type": "property_value",
            "liquidity_class": "illiquid",
            "as_of_date": day,
            "value": value,
            "currency": "SGD",
            "source": "Flat",
        },
    )
    assert response.status_code == 201, response.text


async def _net_worth(client: AsyncClient, day: str) -> Decimal:
    sheet = await _get(client, f"/reports/balance-sheet?as_of_date={day}&currency=SGD")
    return Decimal(sheet["total_assets"]) - Decimal(sheet["total_liabilities"])


def _period(day: str, start: str = "2026-01-01") -> dict[str, str]:
    return {"as_of_date": day, "start_date": start, "end_date": day, "currency": "SGD"}


async def _source_amounts(client: AsyncClient, day: str) -> list[str]:
    """The typed values that the package names as the sources of the total of the assets."""
    params = {**_period(day), "line_id": "balance_sheet.total_assets", "anchor": "source_anchor"}
    response = await client.get("/reports/package/line-details", params=params)
    assert response.status_code == 200, response.text
    return [
        str(detail["amount"])
        for detail in response.json()["details"]
        if detail["source_kind"] == "pricing_valuation_observation"
    ]


@pytest.mark.no_ledger_journey(reason="a value typed without an account posts no entry")
async def test_a_typed_property_value_counts_from_its_date_until_a_later_one(client: AsyncClient) -> None:
    await _property(client, "2026-02-01", "300000.00")
    assert await _net_worth(client, "2026-01-31") == 0
    assert await _net_worth(client, "2026-02-28") == Decimal("300000.00")

    await _property(client, "2026-03-01", "320000.00")
    # A correction of the same day takes the place of the value it corrects.
    await _property(client, "2026-03-01", "325000.00")

    assert await _net_worth(client, "2026-02-28") == Decimal("300000.00")
    assert await _net_worth(client, "2026-03-31") == Decimal("325000.00")
    assert await _source_amounts(client, "2026-02-28") == ["300000.00"]
    assert await _source_amounts(client, "2026-03-31") == ["325000.00"]
    params = {**_period("2026-03-31"), "include_restricted": "true"}
    preview = await client.get("/reports/package", params=params)
    assert Decimal(preview.json()["sections"]["balance_sheet"]["total_assets"]) == Decimal("325000.00")


async def test_an_opening_balance_by_hand_is_in_the_balance_sheet_and_the_cash_flow(client: AsyncClient) -> None:
    bank = await _account(client, "Savings", "ASSET", nature="cash")
    body = {"entry_date": "2026-01-01", "balances": {bank: "1000.00"}}
    opened = await client.post("/accounts/opening-balances", json=body)
    assert opened.status_code == 201, opened.text
    # Saying the same again changes nothing.
    again = await client.post("/accounts/opening-balances", json=body)
    assert again.status_code == 201 and again.json()["id"] == opened.json()["id"], again.text

    assert await _net_worth(client, "2026-01-31") == Decimal("1000.00")
    for start, end, beginning, stock in (
        ("2026-01-01", "2026-01-31", "1000.00", "0"),
        ("2026-02-01", "2026-02-28", "1000.00", "0"),
        ("2025-12-01", "2026-01-31", "0.00", "1000.00"),
    ):
        flow = await _get(client, f"/reports/cash-flow?start_date={start}&end_date={end}&currency=SGD")
        summary = flow["summary"]
        assert (Decimal(summary["beginning_cash"]), Decimal(summary["ending_cash"])) == (
            Decimal(beginning),
            Decimal("1000.00"),
        )
        assert Decimal(summary["net_cash_flow"]) == 0
        assert Decimal(flow["cash_bridge"].get("opening_stock_adjustment", "0")) == Decimal(stock)
    readiness = await _get(client, "/accounts/opening-balance-readiness")
    assert (readiness["has_opening_entry"], readiness["needs_opening_balance"]) == (True, False)


async def _upload_bank(client: AsyncClient, account: str) -> str:
    rows = "".join(
        f"SGD,2026-03-01,2026-03-31,1000.00,1400.00,{day},{memo},{out},{into}\n"
        for day, memo, out, into in (
            ("2026-03-02", "Salary", "", "500.00"),
            ("2026-03-09", "Grocery", "100.00", ""),
        )
    )
    response = await client.post(
        "/statements",
        files={"file": ("march.csv", (_BANK_HEADER + rows).encode(), "text/csv")},
        data={"institution": "DBS", "account_id": account},
    )
    assert response.status_code == 202, response.text
    await wait_for_parse_tasks()
    return response.json()["id"]


async def test_the_runs_of_a_file_are_listed_on_its_page(client: AsyncClient) -> None:
    statement = await _upload_bank(client, await _account(client, "Savings", "ASSET", nature="cash"))

    runs = await _get(client, f"/statements/{statement}/runs")

    assert [(run["seq"], run["kind"], run["state"]) for run in runs["items"]] == [
        (1, "extract", "succeeded"),
        (2, "classify", "succeeded"),
    ]


async def test_a_package_is_frozen_listed_opened_and_downloaded(client: AsyncClient) -> None:
    statement = await _upload_bank(client, await _account(client, "Savings", "ASSET", nature="cash"))
    for row, category in (("Salary", "SALARY"), ("Grocery", "GROCERIES")):
        rows = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
        about = next(f"event {of['event_id']}" for of in rows if of["text"] == row)
        said = await client.put("/book/judgements", json={"about": about, "category": category})
        assert said.status_code == 204, said.text

    period = _period("2026-03-31", start="2026-03-01")
    created = await client.post("/reports/package/snapshots", json=period)
    assert created.status_code == 200, created.text
    frozen = created.json()
    sheet = frozen["document"]["sections"]["balance_sheet"]
    assert (frozen["status"], frozen["document"]["readiness"]["state"]) == ("trusted", "ready")
    assert Decimal(sheet["total_assets"]) == Decimal("1400.00")

    [listed] = await _get(client, "/reports/package/snapshots")
    assert (listed["id"], listed["status"], listed["readiness_state"]) == (frozen["id"], "trusted", "ready")
    url = f"/reports/package/snapshots/{frozen['id']}"
    assert (await _get(client, url))["document"] == frozen["document"]
    exported = {fmt: await client.get(f"{url}/exports", params={"format": fmt}) for fmt in ("json", "csv", "zip")}
    assert {fmt: response.status_code for fmt, response in exported.items()} == {"json": 200, "csv": 200, "zip": 200}
    assert exported["json"].json()["document"] == frozen["document"]
    rows = list(csv.DictReader(io.StringIO(exported["csv"].text)))
    amounts = {row["line_id"]: row["amount"] for row in rows}
    assert Decimal(amounts["balance_sheet.total_assets"]) == Decimal("1400.00")
    anchored = next(row for row in rows if row["line_id"] == "balance_sheet.total_assets")
    assert "statement_result:" in anchored["evidence_bundle_references"]
    with zipfile.ZipFile(io.BytesIO(exported["zip"].content)) as archive:
        assert sorted(archive.namelist()) == [
            "balance_sheet.csv",
            "cash_flow.csv",
            "income_statement.csv",
            "manifest.json",
        ]
        assert json.loads(archive.read("manifest.json"))["status"] == "trusted"
