import { expect, test, type Page } from "@playwright/test";
import { MOBILE_PROJECT_NAME } from "../playwright.config";
import {
  T,
  gotoReady,
  hdg,
  installApiMocks,
  noHScroll,
  reviewQueue,
  stmtFixture,
  tid,
  transfersSummary,
  vis,
} from "./helpers";

const SF = "visual-smoke-statement-june-2026.pdf",
  VT = "Visual smoke transaction";
const routes = {
  "/api/accounts": {
    items: [
      {
        id: "cash-visual",
        name: "Operating Cash",
        code: "1010",
        type: "ASSET",
        currency: "SGD",
        balance: "12500.00",
        is_active: true,
      },
    ],
    total: 1,
  },
  "/api/reconciliation/transfers/summary": transfersSummary(),
  "/api/statements": {
    items: [
      stmtFixture("stmt-visual", {
        original_filename: SF,
        confidence_score: 94,
        transactions: [{ id: "t1", amount: "123.45", description: VT }],
      }),
    ],
    total: 1,
  },
  "/api/statements/pending-review": {
    items: [{ id: "stmt-visual" }],
    total: 1,
  },
  "/api/statements/stmt-visual*": stmtFixture("stmt-visual", {
    account_id: "cash-visual",
    original_filename: SF,
    transactions: [
      {
        id: "txn-visual-1",
        txn_date: "2026-06-05",
        description: VT,
        amount: "123.45",
        direction: "OUT",
        currency: "SGD",
        confidence: "high",
        confidence_tier: "high",
      },
    ],
  }),
  "/api/reconciliation/review-queue": reviewQueue(),
};

async function checkPage(
  page: Page,
  path: string,
  heading: string,
  mobile: boolean,
  text?: string,
) {
  await gotoReady(page, path);
  if (mobile) await vis(page.getByRole("navigation", { name: "Primary" }));
  else {
    await vis(page.getByRole("navigation", { name: "Sidebar navigation" }));
    await expect(
      page.getByRole("navigation", { name: "Open workspace tabs" }),
    ).toBeVisible();
  }
  await vis(hdg(page, heading));
  await noHScroll(page);
  expect(
    (await page.screenshot({ fullPage: true })).byteLength,
  ).toBeGreaterThan(T);
  if (text) await expect(page.getByText(text)).toBeVisible();
}

test.describe("AC16.30.5 visual smoke", () => {
  test.beforeEach(({ page }) => installApiMocks(page, "v", routes));
  test("captures representative app-shell, accounts, statements, and review pages", async ({
    page,
  }, testInfo) => {
    const mobile = testInfo.project.name === MOBILE_PROJECT_NAME;
    if (!mobile) {
      await page.setViewportSize({ width: 1440, height: 1000 });
    }
    const sel = mobile
      ? "stage1-mobile-transaction-card-txn-visual-1"
      : "stage1-desktop-transaction-region";
    await checkPage(
      page,
      "/settings?tab=accounts",
      "Accounts",
      mobile,
      "Operating Cash",
    );
    await checkPage(page, "/upload", "Upload", mobile, SF);
    await checkPage(page, "/statements/stmt-visual", SF, mobile);
    await expect(tid(page, sel).getByText(VT)).toBeVisible();
  });
});
// AC-meta.fe-app-shell.34
