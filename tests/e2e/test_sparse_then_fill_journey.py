from __future__ import annotations

import calendar
import functools
import uuid
from datetime import date
from decimal import Decimal

import httpx
import pytest
from playwright.async_api import Page, expect
from tests.fixtures.provider_review import FixtureDisposition, FixtureEnvelope

from tests.e2e._journey_helpers import (
    assert_pinned_via_client,
    auth_headers,
    create_account,
    create_opening_balances,
    e2e_tls_verify,
    gather_bounded,
    get_json,
    get_url,
    post_json,
    upload_parse_and_approve_csv,
)
from tests.e2e.journey_checkpoint import checkpoint
from tests.e2e.transport_retry import ReconnectCount, get_with_reconnect

CURRENCY, YEAR_START, YEAR_END = "SGD", "2026-01-01", "2026-12-31"
INITIAL_OPENING_BALANCE = Decimal("10000.00")
MONTHLY_SALARY = Decimal("5000.00")
MONTHLY_RENT = Decimal("1500.00")
MONTHLY_NET = MONTHLY_SALARY - MONTHLY_RENT
EXPECTED_FULL_YEAR_NET_INCOME = MONTHLY_NET * 12
EXPECTED_ENDING_CASH = INITIAL_OPENING_BALANCE + EXPECTED_FULL_YEAR_NET_INCOME
CSV_HEADER = "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
DISPOSITIONS = {
    "salary credit acme": FixtureDisposition(
        "income", "INCOME", "Monthly salary credit", "SALARY"
    ),
    "rent payment landlord": FixtureDisposition(
        "expense", "EXPENSE", "Monthly rent expense", "HOUSING"
    ),
}


async def _upload_month(
    client: httpx.AsyncClient,
    *,
    account_id: str,
    month_idx: int,
    reconnects: ReconnectCount,
    get_fn,
) -> str:
    p_start = date(2026, month_idx, 1)
    p_end = date(2026, month_idx, calendar.monthrange(2026, month_idx)[1])
    m_open = INITIAL_OPENING_BALANCE + MONTHLY_NET * (month_idx - 1)
    m_close = m_open + MONTHLY_NET
    filename = f"sparse_2026_{month_idx:02d}_{uuid.uuid4().hex[:6]}.csv"
    csv_text = "\n".join(
        [
            CSV_HEADER,
            f"{CURRENCY},{p_start},{p_end},{m_open},{m_close},{date(2026, month_idx, 5)},Salary Credit ACME,{MONTHLY_SALARY}",
            f"{CURRENCY},{p_start},{p_end},{m_open},{m_close},{date(2026, month_idx, 20)},Rent Payment Landlord,-{MONTHLY_RENT}",
            "",
        ]
    )
    await upload_parse_and_approve_csv(
        client,
        filename=filename,
        csv_bytes=csv_text.encode("utf-8"),
        institution="Sparse Fill Proof Bank",
        account_id=account_id,
        dispositions=DISPOSITIONS,
        expected_txns=2,
        reconnects=reconnects,
        get=get_fn,
        envelope=FixtureEnvelope(
            currency=CURRENCY,
            period_start=p_start,
            period_end=p_end,
            opening_balance=m_open,
            closing_balance=m_close,
            rationale="The generated monthly CSV declares these source facts.",
        ),
    )
    return filename


async def _gap_equity_balance(
    client: httpx.AsyncClient, reconnects: ReconnectCount
) -> Decimal:
    bs = await get_json(
        client,
        "/reports/balance-sheet",
        reconnects=reconnects,
        as_of_date=YEAR_END,
        currency=CURRENCY,
    )
    gap_line = next(
        (
            line
            for line in bs.get("equity", [])
            if str(line.get("name") or "")
            .lower()
            .startswith("unexplained statement gap equity")
        ),
        None,
    )
    if gap_line is None or gap_line.get("amount") is None:
        return Decimal("0.00")
    return abs(Decimal(str(gap_line["amount"])))


@pytest.mark.e2e
@pytest.mark.journey
async def test_sparse_statements_surface_gaps_and_converge_when_middle_months_arrive(
    authenticated_page_unique: Page, record_property
) -> None:
    """Two distant statements expose missing months & 3198 plug, then converge as middle months arrive (#2976)."""
    page, reconnects = authenticated_page_unique, ReconnectCount()
    try:
        async with httpx.AsyncClient(
            headers=await auth_headers(page), verify=e2e_tls_verify(), timeout=120.0
        ) as client:
            await assert_pinned_via_client(
                client, record_property, reconnects=reconnects
            )
            account_id = await create_account(
                client, "Sparse Fill Proof Savings", currency=CURRENCY
            )
            await create_opening_balances(
                client,
                entry_date="2025-12-31",
                balances={account_id: str(INITIAL_OPENING_BALANCE)},
                currency=CURRENCY,
                memo="Opening cash before 2026 sparse statements",
            )

            async def _reconnecting_get(url: str) -> httpx.Response:
                return await get_with_reconnect(client, url, reconnects)

            # Step 1: Upload months 1 and 12 (10 missing intermediate months -> 35,000.00 in 3198)
            await gather_bounded(
                [
                    functools.partial(
                        _upload_month,
                        client,
                        account_id=account_id,
                        month_idx=month_idx,
                        reconnects=reconnects,
                        get_fn=_reconnecting_get,
                    )
                    for month_idx in (1, 12)
                ]
            )

            dq_step1 = await get_json(
                client,
                "/reports/data-quality",
                reconnects=reconnects,
                as_of_date=YEAR_END,
                currency=CURRENCY,
            )
            assert dq_step1["temporal_continuity_invariant"]["is_healthy"] is False
            upload_actions = [
                item
                for item in dq_step1["action_items"]
                if item["action_type"] == "UPLOAD_STATEMENT"
            ]
            assert any(
                item["id"].startswith("upload_statement_")
                and item["id"].endswith("2026-02")
                and item["action_url"] == "/upload?month=2026-02"
                for item in upload_actions
            )

            bs_m1 = await get_json(
                client,
                "/reports/balance-sheet",
                reconnects=reconnects,
                as_of_date="2026-01-31",
                currency=CURRENCY,
            )
            bs_m12 = await get_json(
                client,
                "/reports/balance-sheet",
                reconnects=reconnects,
                as_of_date=YEAR_END,
                currency=CURRENCY,
            )
            assert bs_m1["is_balanced"] is True and Decimal(
                str(bs_m1["total_assets"])
            ) == Decimal("13500.00")
            assert (
                bs_m12["is_balanced"] is True
                and Decimal(str(bs_m12["total_assets"])) == EXPECTED_ENDING_CASH
            )
            assert await _gap_equity_balance(client, reconnects) == Decimal("35000.00")

            inc_step1 = await get_json(
                client,
                "/reports/income-statement",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=YEAR_END,
                currency=CURRENCY,
            )
            cf_step1 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=YEAR_END,
                currency=CURRENCY,
            )
            assert Decimal(str(inc_step1["net_income"])) == Decimal("7000.00")
            assert Decimal(str(cf_step1["summary"]["net_cash_flow"])) == Decimal(
                "7000.00"
            )
            assert Decimal(
                str(cf_step1["cash_bridge"]["opening_stock_adjustment"])
            ) == Decimal("35000.00")
            assert cf_step1["cash_bridge"]["opening_gap_months"] == [
                f"2026-{m:02d}" for m in range(2, 12)
            ]

            pkg_step1 = await get_json(
                client,
                "/reports/package",
                reconnects=reconnects,
                framework_id="personal_us_gaap_like",
                start_date=YEAR_START,
                end_date=YEAR_END,
                as_of_date=YEAR_END,
                currency=CURRENCY,
            )
            assert pkg_step1["readiness"]["state"] == "blocked"
            assert "statement_continuity_gap" in {
                b["code"] for b in pkg_step1["readiness"]["blockers"]
            }
            snap_step1 = await post_json(
                client,
                "/reports/package/snapshots",
                json={
                    "start_date": YEAR_START,
                    "end_date": YEAR_END,
                    "as_of_date": YEAR_END,
                    "currency": CURRENCY,
                },
                expected_status=(200,),
            )
            assert snap_step1["status"] == "draft"
            assert snap_step1["readiness_state"] == "blocked"

            # Prove live UI renders the blocked package readiness card and 3198 cash-flow warning before gap fill.
            await page.goto(
                get_url(
                    f"/reports?tab=package&start={YEAR_START}&end={YEAR_END}&currency={CURRENCY}"
                ),
                wait_until="domcontentloaded",
            )
            await page.get_by_role("button", name="US-like").click()
            readiness_card = page.locator("#package-readiness")
            await expect(readiness_card).to_contain_text(
                "Statement continuity gap", timeout=30000
            )
            await page.goto(
                get_url(
                    f"/reports?tab=cash-flow&start={YEAR_START}&end={YEAR_END}&currency={CURRENCY}"
                ),
                wait_until="domcontentloaded",
            )
            await expect(
                page.get_by_text("Opening gap adjustment (3198)")
            ).to_be_visible(timeout=30000)

            # Step 2: Upload month 6 (missing months fall from 10 to 9; 3198 falls from 35,000.00 to 31,500.00)
            await _upload_month(
                client,
                account_id=account_id,
                month_idx=6,
                reconnects=reconnects,
                get_fn=_reconnecting_get,
            )
            assert await _gap_equity_balance(client, reconnects) == Decimal("31500.00")
            cf_step2 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=YEAR_END,
                currency=CURRENCY,
            )
            expected_step2_gaps = [f"2026-{m:02d}" for m in range(2, 12) if m != 6]
            assert len(cf_step2["cash_bridge"]["opening_gap_months"]) == 9
            assert cf_step2["cash_bridge"]["opening_gap_months"] == expected_step2_gaps

            for covered_month in (1, 6, 12):
                m_start = date(2026, covered_month, 1).isoformat()
                m_end = date(
                    2026, covered_month, calendar.monthrange(2026, covered_month)[1]
                ).isoformat()
                m_cf = await get_json(
                    client,
                    "/reports/cash-flow",
                    reconnects=reconnects,
                    start_date=m_start,
                    end_date=m_end,
                    currency=CURRENCY,
                )
                assert Decimal(str(m_cf["summary"]["net_cash_flow"])) == MONTHLY_NET

            # Step 3: Upload remaining 9 months -> 3198 returns to 0.00, full year net income = 42,000.00, package trusted
            await gather_bounded(
                [
                    functools.partial(
                        _upload_month,
                        client,
                        account_id=account_id,
                        month_idx=month_idx,
                        reconnects=reconnects,
                        get_fn=_reconnecting_get,
                    )
                    for month_idx in (2, 3, 4, 5, 7, 8, 9, 10, 11)
                ]
            )

            assert await _gap_equity_balance(client, reconnects) == Decimal("0.00")
            inc_step3 = await get_json(
                client,
                "/reports/income-statement",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=YEAR_END,
                currency=CURRENCY,
            )
            cf_step3 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=YEAR_END,
                currency=CURRENCY,
            )
            assert (
                Decimal(str(inc_step3["net_income"])) == EXPECTED_FULL_YEAR_NET_INCOME
            )
            assert (
                Decimal(str(cf_step3["summary"]["net_cash_flow"]))
                == EXPECTED_FULL_YEAR_NET_INCOME
            )
            assert "opening_gap_months" not in cf_step3["cash_bridge"]
            snap_step3 = await post_json(
                client,
                "/reports/package/snapshots",
                json={
                    "start_date": YEAR_START,
                    "end_date": YEAR_END,
                    "as_of_date": YEAR_END,
                    "currency": CURRENCY,
                },
                expected_status=(200,),
            )
            assert snap_step3["status"] == "trusted"

        await page.goto(
            get_url(
                f"/reports?tab=cash-flow&start={YEAR_START}&end={YEAR_END}&currency={CURRENCY}"
            ),
            wait_until="domcontentloaded",
        )
        recon_card = page.get_by_label("Cash reconciliation")
        await expect(recon_card).to_contain_text("✓ Reconciles", timeout=30000)
        await expect(recon_card).to_contain_text(
            f"{EXPECTED_ENDING_CASH:,.2f}", timeout=30000
        )
        checkpoint(record_property, "UC-06", "UC-43", "UC-45")
    finally:
        record_property("get_reconnects", reconnects.value)
