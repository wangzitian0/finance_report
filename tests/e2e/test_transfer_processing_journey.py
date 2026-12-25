from __future__ import annotations

import uuid
from decimal import Decimal

import httpx
import pytest

from tests.e2e._journey_helpers import (
    api_url,
    assert_pinned_via_client,
    create_account,
    e2e_tls_verify,
    get_json,
    upload_statement,
    wait_for_statement,
)
from tests.e2e.journey_checkpoint import checkpoint

CURRENCY = "SGD"
TRANSFER_DESCRIPTION = "Funds transfer between own accounts Account A to Account B reference TRF20260310001"
CSV_HEADER = "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"


async def _upload_month(
    client: httpx.AsyncClient,
    account_id: str,
    institution: str,
    period: tuple[str, str],
    balances: tuple[str, str],
    row: tuple[str, str, str],
) -> str:
    """Upload a statement of one row. It proves itself, so it is in the books without a click."""
    day, description, amount = row
    facts = ",".join((CURRENCY, *period, *balances, day, description, amount))
    statement_id = await upload_statement(
        client,
        filename=f"transfer_proof_{uuid.uuid4().hex[:8]}.csv",
        content=f"{CSV_HEADER}\n{facts}\n".encode(),
        content_type="text/csv",
        institution=institution,
        account_id=account_id,
        label=institution,
    )
    await wait_for_statement(
        client,
        statement_id,
        poll_seconds=1.0,
        target_statuses=("approved",),
        fail_statuses=("rejected",),
    )
    return statement_id


async def _row(client: httpx.AsyncClient, statement_id: str) -> dict:
    [row] = (await get_json(client, "/book/rows", statement_id=statement_id))["items"]
    return row


async def _sheet_and_result(
    client: httpx.AsyncClient, start: str, end: str
) -> tuple[Decimal, Decimal, Decimal]:
    """Total assets at the end, and what was earned and spent between."""
    sheet = await get_json(
        client, "/reports/balance-sheet", as_of_date=end, currency=CURRENCY
    )
    income = await get_json(
        client,
        "/reports/income-statement",
        start_date=start,
        end_date=end,
        currency=CURRENCY,
    )
    assert sheet["is_balanced"] is True
    return (
        Decimal(sheet["total_assets"]),
        Decimal(income["total_income"]),
        Decimal(income["total_expenses"]),
    )


@pytest.mark.uc("UC-27", "UC-28")
@pytest.mark.e2e
@pytest.mark.journey
async def test_transfer_between_accounts_clears_through_processing(
    auth_headers_unique: dict[str, str], record_property
) -> None:
    async with httpx.AsyncClient(
        headers=auth_headers_unique, verify=e2e_tls_verify(), timeout=120.0
    ) as client:
        await assert_pinned_via_client(client, record_property)
        accounts = {
            name: await create_account(client, name, currency=CURRENCY)
            for name in (
                "Transfer Proof A",
                "Transfer Proof B",
                "Transfer Review A",
                "Transfer Review B",
            )
        }

        async def upload(
            name: str, period: tuple[str, str], balances: tuple[str, str], row
        ) -> str:
            return await _upload_month(
                client, accounts[name], f"{name} Bank", period, balances, row
            )

        # The two sides of a transfer clear each other: neither is earned nor spent.
        march = ("2026-03-01", "2026-03-31")
        left = await upload(
            "Transfer Proof A",
            march,
            ("1000.00", "500.00"),
            ("2026-03-10", TRANSFER_DESCRIPTION, "-500.00"),
        )
        came = await upload(
            "Transfer Proof B",
            march,
            ("200.00", "700.00"),
            ("2026-03-11", TRANSFER_DESCRIPTION, "500.00"),
        )
        assert (await _row(client, left))["transfer_with"]["statement_id"] == came
        assert (await _row(client, came))["transfer_with"]["statement_id"] == left
        assert await _sheet_and_result(client, *march) == (Decimal("1200.00"), 0, 0)

        # Rows that are three days apart and have other texts are one transfer as well.
        april = ("2026-04-01", "2026-04-30")
        left = await upload(
            "Transfer Review A",
            april,
            ("1000.00", "700.00"),
            ("2026-04-10", "TRANSFER TO SAVINGS ACCOUNT", "-300.00"),
        )
        came = await upload(
            "Transfer Review B",
            april,
            ("200.00", "500.00"),
            ("2026-04-13", "TRANSFER FROM CURRENT ACCOUNT", "300.00"),
        )
        assert (await _row(client, left))["transfer_with"]["statement_id"] == came

        # Money that left at the end of a month and has not arrived is in transit: still owned, not spent.
        may = ("2026-05-01", "2026-05-31")
        sent = await upload(
            "Transfer Review A",
            may,
            ("700.00", "600.00"),
            ("2026-05-31", "TRANSFER TO SAVINGS ACCOUNT", "-100.00"),
        )
        said = await client.put(
            api_url("/book/judgements"),
            json={
                "about": f"event {(await _row(client, sent))['event_id']}",
                "category": "TRANSFER",
            },
        )
        assert said.status_code == 204, said.text
        assert await _sheet_and_result(client, *may) == (Decimal("2400.00"), 0, 0)

        june = ("2026-06-01", "2026-06-30")
        arrived = await upload(
            "Transfer Review B",
            june,
            ("500.00", "600.00"),
            ("2026-06-02", "TRANSFER FROM CURRENT ACCOUNT", "100.00"),
        )
        assert (await _row(client, sent))["transfer_with"]["statement_id"] == arrived
        assert await _sheet_and_result(client, *june) == (Decimal("2400.00"), 0, 0)
        balances = {
            account["id"]: Decimal(account["balance"])
            for account in (await get_json(client, "/accounts?include_balance=true"))[
                "items"
            ]
        }
        assert [balances[accounts[name]] for name in accounts] == [500, 700, 600, 600]
        checkpoint(record_property, "UC-27", "UC-28")
