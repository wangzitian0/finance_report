import { expect, test } from "@playwright/test";
import { gotoReady, hdg, installApiMocks, noHScroll, vis } from "./helpers";

test.describe("Portfolio dual-table verification and dividend withholding", () => {
  test("verifies UC-32 dual-table badges and UC-34 dividend withholding POST /portfolio/{ticker}/dividends", async ({
    page,
  }) => {
    const dividendBodies: Array<Record<string, unknown>> = [];
    const holdings = [
      {
        id: "h-aapl",
        user_id: "u-portfolio",
        account_id: "acc-ibkr",
        asset_identifier: "AAPL",
        quantity: "10.000000",
        cost_basis: "1500.00",
        market_value: "1800.00",
        unrealized_pnl: "300.00",
        unrealized_pnl_percent: "20.00",
        currency: "USD",
        native_cost_basis: "1500.00",
        native_currency: "USD",
        acquisition_date: "2026-01-15",
        disposal_date: null,
        status: "active",
        cost_basis_method: "FIFO",
        verification_state: "VERIFIED_DUAL_TABLE",
        account_name: "Interactive Brokers",
        asset_type: "stock",
        sector: "Technology",
        geography: "US",
        provenance: "imported",
      },
      {
        id: "h-vwra",
        user_id: "u-portfolio",
        account_id: "acc-moomoo",
        asset_identifier: "VWRA",
        quantity: "25.000000",
        cost_basis: null,
        market_value: "3200.00",
        unrealized_pnl: null,
        unrealized_pnl_percent: null,
        currency: "USD",
        native_cost_basis: null,
        native_currency: "USD",
        acquisition_date: "2026-02-01",
        disposal_date: null,
        status: "active",
        cost_basis_method: null,
        verification_state: "SNAPSHOT_ONLY",
        account_name: "Moomoo",
        asset_type: "etf",
        sector: "Broad Market",
        geography: "Global",
        provenance: "imported",
      },
    ];
    const recordedDividends: Array<Record<string, unknown>> = [];

    await installApiMocks(page, "u-portfolio", (pathname) => {
      if (pathname === "/api/portfolio/holdings") {
        return { items: holdings, total: holdings.length, warnings: [] };
      }
      if (pathname === "/api/portfolio/summary") {
        return {
          total_market_value: "5000.00",
          total_cost_basis: null,
          total_unrealized_pnl: null,
          total_unrealized_pnl_percent: null,
          total_realized_pnl: "0.00",
          total_realized_pnl_percent: "0.00",
          net_pnl: null,
          net_pnl_percent: null,
          positions_without_cost_count: 1,
          holdings_count: 2,
          active_positions_count: 2,
          disposed_positions_count: 0,
          currency: "USD",
          realized_pnl_ytd: "0.00",
          dividend_income_ytd: "0.00",
        };
      }
      if (pathname.startsWith("/api/portfolio/allocation/")) return [];
      if (pathname === "/api/portfolio/performance/report-schedule") {
        return {
          period_start: "2026-01-01",
          period_end: "2026-05-15",
          as_of_date: "2026-05-15",
          currency: "USD",
          xirr: null,
          time_weighted_return: null,
          money_weighted_return: null,
          realized_pnl: "0.00",
          unrealized_pnl: null,
          dividend_income: "0.00",
          dividend_yield: null,
          holdings: [],
          allocation: [],
          data_freshness: { latest_price_date: "2026-05-15", market_data_provider: "IBKR", stale: false, stale_holdings: [], manual_override_basis: null },
          source_links: [],
          notes: [],
        };
      }
      if (pathname === "/api/reports/net-worth/allocation") {
        return {
          as_of_date: "2026-05-15",
          currency: "USD",
          include_restricted: true,
          total_assets: "5000.00",
          total_liabilities: "0.00",
          net_worth: "5000.00",
          rows: [],
          excluded_holdings: [],
        };
      }
      if (pathname === "/api/portfolio/AAPL/dividends") return recordedDividends;
      if (pathname === "/api/portfolio/AAPL/realized") return [];
      if (pathname === "/api/accounts") return { items: [], total: 0 };
      if (pathname === "/api/pricing/manual-valuations") return { items: [], total: 0 };
      if (pathname === "/api/pricing/market-data/status") return { stale: false };
      return {};
    });

    await page.route("**/api/portfolio/AAPL/dividends", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        dividendBodies.push(body);
        const created = {
          id: "div-aapl-1",
          ex_date: body.payment_date,
          pay_date: body.payment_date,
          amount: body.amount,
          currency: body.currency,
          reinvested: false,
          journal_entry_id: "je-div-1",
        };
        recordedDividends.push(created);
        await route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify(created) });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(recordedDividends) });
    });

    await gotoReady(page, "/portfolio");
    await vis(hdg(page, "Portfolio"));
    await expect(page.getByTestId("verification-badge-VERIFIED_DUAL_TABLE")).toBeVisible();
    await expect(page.getByTestId("verification-badge-SNAPSHOT_ONLY")).toBeVisible();
    await noHScroll(page);

    await page.getByRole("link", { name: "AAPL" }).click();
    await expect(page).toHaveURL(/ticker=AAPL/);
    await page.getByRole("tab", { name: "Dividends" }).click();
    await page.getByTestId("dividend-payment-date").fill("2026-05-15");
    await page.getByTestId("dividend-gross-amount").fill("100.00");
    await page.getByTestId("dividend-withholding-tax").fill("15.00");
    await page.getByTestId("submit-dividend").click();

    await expect.poll(() => dividendBodies.length).toBe(1);
    expect(dividendBodies[0]).toEqual({
      payment_date: "2026-05-15",
      amount: "100.00",
      withholding_tax: "15.00",
      currency: "USD",
      dividend_type: "ordinary",
    });
    await expect(page.getByText("$100.00")).toBeVisible();
    await noHScroll(page);
  });
});
