from __future__ import annotations

import calendar
import uuid
from dataclasses import dataclass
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
    get_json,
    get_url,
    post_json,
    say_what_the_money_was,
    upload_parse_and_approve_csv,
)
from tests.e2e.journey_checkpoint import checkpoint
from tests.e2e.transport_retry import ReconnectCount, get_with_reconnect

CURRENCY, YEAR_START = "SGD", "2026-01-01"
INITIAL_OPENING_BALANCE = Decimal("10000.00")
MONTHLY_SALARY = Decimal("5000.00")
MONTHLY_RENT = Decimal("1500.00")
MONTHLY_NET = MONTHLY_SALARY - MONTHLY_RENT
CSV_HEADER = "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
DISPOSITIONS = {
    "salary credit acme": FixtureDisposition(
        "income", "INCOME", "Monthly salary credit", "SALARY"
    ),
    "rent payment landlord": FixtureDisposition(
        "expense", "EXPENSE", "Monthly rent expense", "HOUSING"
    ),
}


@dataclass(frozen=True)
class SparseWindow:
    """A window of 2026 months: the first and the last arrive, then ``middle``, then the rest."""

    total_months: int
    middle: int


# The gate runs four months (#3479). A longer window repeats the same upload-and-approve
# step, so the 12-month window is a scheduled soak (test_sparse_then_fill_soak.py, #3488).
GATE_WINDOW = SparseWindow(total_months=4, middle=2)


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
    client: httpx.AsyncClient, reconnects: ReconnectCount, year_end: str
) -> Decimal:
    bs = await get_json(
        client,
        "/reports/balance-sheet",
        reconnects=reconnects,
        as_of_date=year_end,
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


@pytest.mark.uc("UC-06", "UC-42", "UC-45")
@pytest.mark.e2e
@pytest.mark.journey
async def test_sparse_statements_surface_gaps_and_converge_when_middle_months_arrive(
    authenticated_page_unique: Page, record_property
) -> None:
    """Two distant statements expose missing months & 3198 plug, then converge as middle months arrive (#2976); the converged window ties out end to end (UC-06/42/43/45, #3479)."""
    await run_sparse_then_fill(authenticated_page_unique, record_property, GATE_WINDOW)


async def run_sparse_then_fill(
    page: Page, record_property, window: SparseWindow
) -> None:
    total, middle = window.total_months, window.middle
    year_end = date(2026, total, calendar.monthrange(2026, total)[1]).isoformat()
    total_income = MONTHLY_SALARY * total
    total_expenses = MONTHLY_RENT * total
    window_net_income = total_income - total_expenses
    ending_cash = INITIAL_OPENING_BALANCE + window_net_income
    rest = [month for month in range(2, total) if month != middle]
    # Each missing month plugs MONTHLY_NET into 3198: all but the ends, then one fewer.
    step1_gap_plug = MONTHLY_NET * (total - 2)
    step2_gap_plug = MONTHLY_NET * (total - 3)
    reconnects = ReconnectCount()
    try:
        async with httpx.AsyncClient(
            headers=await auth_headers(page), verify=e2e_tls_verify(), timeout=120.0
        ) as client:
            await assert_pinned_via_client(
                client, record_property, reconnects=reconnects
            )
            # The owner says what the account is: a trusted package needs the nature of every account that holds
            # money (#3508). The counter accounts of the review need none, because their categories place them.
            account_id = await create_account(
                client, "Sparse Fill Proof Savings", currency=CURRENCY, nature="cash"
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

            uploaded_filenames: list[str] = []

            async def _upload(month_idx: int) -> None:
                uploaded_filenames.append(
                    await _upload_month(
                        client,
                        account_id=account_id,
                        month_idx=month_idx,
                        reconnects=reconnects,
                        get_fn=_reconnecting_get,
                    )
                )

            # Step 1: the first and last months; each month between them is missing
            for month_idx in (1, total):
                await _upload(month_idx)
            # Each payer is asked once. The answer holds for the files that come later.
            await say_what_the_money_was(
                client,
                {"Salary Credit ACME": "SALARY", "Rent Payment Landlord": "HOUSING"},
            )

            dq_step1 = await get_json(
                client,
                "/reports/data-quality",
                reconnects=reconnects,
                as_of_date=year_end,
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
            bs_end = await get_json(
                client,
                "/reports/balance-sheet",
                reconnects=reconnects,
                as_of_date=year_end,
                currency=CURRENCY,
            )
            assert bs_m1["is_balanced"] is True and Decimal(
                str(bs_m1["total_assets"])
            ) == Decimal("13500.00")
            assert (
                bs_end["is_balanced"] is True
                and Decimal(str(bs_end["total_assets"])) == ending_cash
            )
            assert (
                await _gap_equity_balance(client, reconnects, year_end)
                == step1_gap_plug
            )

            inc_step1 = await get_json(
                client,
                "/reports/income-statement",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=year_end,
                currency=CURRENCY,
            )
            cf_step1 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=year_end,
                currency=CURRENCY,
            )
            assert Decimal(str(inc_step1["net_income"])) == Decimal("7000.00")
            assert Decimal(str(cf_step1["summary"]["net_cash_flow"])) == Decimal(
                "7000.00"
            )
            assert (
                Decimal(str(cf_step1["cash_bridge"]["opening_stock_adjustment"]))
                == step1_gap_plug
            )
            assert cf_step1["cash_bridge"]["opening_gap_months"] == [
                f"2026-{m:02d}" for m in range(2, total)
            ]

            pkg_step1 = await get_json(
                client,
                "/reports/package",
                reconnects=reconnects,
                framework_id="personal_us_gaap_like",
                start_date=YEAR_START,
                end_date=year_end,
                as_of_date=year_end,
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
                    "end_date": year_end,
                    "as_of_date": year_end,
                    "currency": CURRENCY,
                },
                expected_status=(200,),
            )
            assert snap_step1["status"] == "draft"
            assert snap_step1["readiness_state"] == "blocked"

            # Prove live UI renders the blocked package readiness card and 3198 cash-flow warning before gap fill.
            await page.goto(
                get_url(
                    f"/reports?tab=package&start={YEAR_START}&end={year_end}&currency={CURRENCY}"
                ),
                wait_until="domcontentloaded",
            )
            await page.get_by_role("button", name="US-like", exact=True).click()
            readiness_card = page.locator("#package-readiness")
            await expect(readiness_card).to_contain_text(
                "Statement continuity gap", timeout=30000
            )
            await page.goto(
                get_url(
                    f"/reports?tab=cash-flow&start={YEAR_START}&end={year_end}&currency={CURRENCY}"
                ),
                wait_until="domcontentloaded",
            )
            await expect(
                page.get_by_text("Opening gap adjustment (3198)")
            ).to_be_visible(timeout=30000)

            # Step 2: one middle month arrives; one missing month and its plug go
            await _upload(middle)
            assert (
                await _gap_equity_balance(client, reconnects, year_end)
                == step2_gap_plug
            )
            cf_step2 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=year_end,
                currency=CURRENCY,
            )
            assert cf_step2["cash_bridge"]["opening_gap_months"] == [
                f"2026-{m:02d}" for m in rest
            ]

            for covered_month in (1, middle, total):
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

            # Step 3: the other months arrive -> 3198 returns to 0.00 and the package is trusted
            for month_idx in rest:
                await _upload(month_idx)

            assert await _gap_equity_balance(client, reconnects, year_end) == Decimal(
                "0.00"
            )
            inc_step3 = await get_json(
                client,
                "/reports/income-statement",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=year_end,
                currency=CURRENCY,
            )
            cf_step3 = await get_json(
                client,
                "/reports/cash-flow",
                reconnects=reconnects,
                start_date=YEAR_START,
                end_date=year_end,
                currency=CURRENCY,
            )
            assert (
                Decimal(str(inc_step3["total_income"])),
                Decimal(str(inc_step3["total_expenses"])),
                Decimal(str(inc_step3["net_income"])),
            ) == (
                total_income,
                total_expenses,
                window_net_income,
            )
            cf_sum = cf_step3["summary"]
            assert (
                Decimal(str(cf_sum["beginning_cash"])),
                Decimal(str(cf_sum["net_cash_flow"])),
                Decimal(str(cf_sum["ending_cash"])),
            ) == (
                INITIAL_OPENING_BALANCE,
                window_net_income,
                ending_cash,
            )
            bs_step3 = await get_json(
                client,
                "/reports/balance-sheet",
                reconnects=reconnects,
                as_of_date=year_end,
                currency=CURRENCY,
            )
            assert (
                bs_step3["is_balanced"] is True
                and Decimal(str(bs_step3["equation_delta"])) == Decimal("0.00")
                and Decimal(str(bs_step3["total_assets"])) == ending_cash
                and Decimal(str(bs_step3["total_equity"]))
                + Decimal(str(bs_step3["net_income"]))
                == ending_cash
            )
            assert "opening_gap_months" not in cf_step3["cash_bridge"]
            snap_step3 = await post_json(
                client,
                "/reports/package/snapshots",
                json={
                    "start_date": YEAR_START,
                    "end_date": year_end,
                    "as_of_date": year_end,
                    "currency": CURRENCY,
                },
                expected_status=(200,),
            )
            assert snap_step3["status"] == "trusted"
            assert (
                len(
                    [
                        s
                        for s in (
                            await get_json(client, "/statements", reconnects=reconnects)
                        )["items"]
                        if s["status"] == "approved"
                    ]
                )
                == total
            )
            coverage = await get_json(
                client,
                "/statements/coverage",
                reconnects=reconnects,
                as_of=year_end,
            )
            acct_cov = next(
                (
                    item
                    for item in coverage.get("items", [])
                    if str(item.get("account_id")) == str(account_id)
                ),
                None,
            )
            assert (
                acct_cov is not None
                and acct_cov["latest_source_date"] == year_end
                and acct_cov["coverage_complete"] is True
                and acct_cov["issues"] == []
            ), coverage

        await page.goto(
            get_url(f"/reports?tab=balance-sheet&end={year_end}&currency={CURRENCY}"),
            wait_until="domcontentloaded",
        )
        for sel in ("#assets", "#equity"):
            await expect(page.locator(sel)).to_contain_text(
                f"{ending_cash:,.2f}", timeout=30000
            )
        await page.goto(
            get_url(
                f"/reports?tab=income-statement&start={YEAR_START}&end={year_end}&currency={CURRENCY}"
            ),
            wait_until="domcontentloaded",
        )
        for label, val in (
            ("Total Income", total_income),
            ("Total Expenses", total_expenses),
            ("Net Income", window_net_income),
        ):
            await expect(page.locator(".card").filter(has_text=label)).to_contain_text(
                f"{val:,.2f}", timeout=30000
            )
        await page.goto(
            get_url(
                f"/reports?tab=cash-flow&start={YEAR_START}&end={year_end}&currency={CURRENCY}"
            ),
            wait_until="domcontentloaded",
        )
        for caption, val in (
            ("Net Cash Flow", window_net_income),
            ("Ending Cash", ending_cash),
        ):
            await expect(
                page.locator(".card").filter(has=page.get_by_text(caption, exact=True))
            ).to_contain_text(f"{val:,.2f}", timeout=30000)
            await expect(page.get_by_label("Cash reconciliation")).to_contain_text(
                f"{val:,.2f}", timeout=30000
            )
        recon_card = page.get_by_label("Cash reconciliation")
        await expect(recon_card).to_contain_text("✓ Reconciles", timeout=30000)
        await expect(recon_card).to_contain_text(f"{ending_cash:,.2f}", timeout=30000)
        await page.goto(get_url("/upload"), wait_until="domcontentloaded")
        await page.locator("main").wait_for(state="visible", timeout=30000)
        await expect(page.get_by_text(f"{total} total")).to_be_visible(timeout=30000)
        for expected_filename in uploaded_filenames:
            row = page.locator(".relative.block").filter(has_text=expected_filename)
            await expect(row).to_be_visible(timeout=30000)
            await expect(row).to_contain_text("Approved")

        async with page.expect_response(
            lambda r: "/api/statements/coverage" in r.url and r.request.method == "GET"
        ) as cov_resp:
            await page.goto(get_url("/upload"), wait_until="domcontentloaded")
        assert (await cov_resp.value).status == 200
        coverage_section = page.get_by_role("region", name="Statement coverage")
        await expect(coverage_section).to_be_visible(timeout=30000)
        await expect(coverage_section).to_contain_text(
            "Sparse Fill Proof Savings", timeout=30000
        )
        await expect(coverage_section).to_contain_text(
            f"{ending_cash:,.2f}", timeout=30000
        )
        await expect(coverage_section).not_to_contain_text("Gap")
        await expect(coverage_section).not_to_contain_text("Overlap")
        checkpoint(record_property, "UC-06", "UC-42", "UC-43", "UC-45")
    finally:
        record_property("get_reconnects", reconnects.value)
