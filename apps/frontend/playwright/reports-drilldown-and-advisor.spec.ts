import { expect, test } from "@playwright/test";
import { gotoReady, hdg, installApiMocks, noHScroll, vis } from "./helpers";

test.describe("Phase 5 balance-sheet diagnostics and AI advisor grounding", () => {
  test("verifies UC-43 equation imbalance diagnostics on /reports and UC-50 /chat advisor page", async ({
    page,
  }) => {
    await installApiMocks(page, "u-phase5", (pathname) => {
      if (pathname === "/api/reports/balance-sheet") {
        return {
          as_of_date: "2026-05-15",
          currency: "SGD",
          assets: [
            {
              account_id: "acc-bank",
              name: "DBS Cash",
              amount: "1000.00",
              provenance: "imported",
              children: [],
            },
          ],
          liabilities: [],
          equity: [
            {
              account_id: "acc-eq",
              name: "Opening Balance",
              amount: "850.00",
              provenance: "imported",
              children: [],
            },
          ],
          total_assets: "1000.00",
          total_liabilities: "0.00",
          total_equity: "850.00",
          net_income: "0.00",
          unrealized_fx_gain_loss: "0.00",
          net_worth_adjustment_gain_loss: "0.00",
          cta_adjustment: "0.00",
          equation_delta: "150.00",
          is_balanced: false,
          fx_warnings: [],
          excluded_holdings: [],
          opening_balance_warnings: [],
          portfolio_warnings: [],
        };
      }
      if (pathname === "/api/reports/balance-sheet/diagnostics") {
        return {
          is_balanced: false,
          equation_delta: "150.00",
          primary_category: "UNPOSTED_DRAFT",
          confidence: 0.9,
          suggested_action:
            "Review 2 pending statement(s) before trusting the balance sheet.",
          details: { unposted_draft_count: 2 },
        };
      }
      if (pathname === "/api/reports/net-worth/timeseries") {
        return { currency: "SGD", granularity: "monthly", points: [], fx_warnings: [] };
      }
      if (pathname === "/api/chat/suggestions") {
        return {
          suggestions: ["How is my balance sheet equation right now?"],
          structured_suggestions: [
            {
              basis: "Balance equation shows unposted draft delta of 150.00.",
              confidence_tier: "DETERMINISTIC",
              source_refs: ["balance_sheet.equation_delta"],
              limitation: "Blocked until pending statements are reviewed.",
              next_action_href: "/reports?tab=balance-sheet",
            },
          ],
        };
      }
      if (pathname === "/api/chat/history") {
        return { sessions: [] };
      }
      return undefined;
    });

    await gotoReady(page, "/reports?tab=balance-sheet");
    await expect(hdg(page, "Reports")).toBeVisible();
    await vis(page.getByTestId("balance-equation-diagnostics"));
    await vis(page.getByText("UNPOSTED_DRAFT"));
    await vis(page.getByText(/Review 2 pending statement\(s\)/i));
    await noHScroll(page);

    await gotoReady(page, "/chat");
    await expect(hdg(page, "AI Advisor")).toBeVisible();
    await vis(
      page.getByText("Balance equation shows unposted draft delta of 150.00."),
    );
    await noHScroll(page);
  });
});
