import { createHash } from "node:crypto";
import { expect, test } from "@playwright/test";
import { gotoReady, installApiMocks, noHScroll, tid, vis } from "./helpers";

test.describe("Reconciliation adjustment, payroll split, and valuation SHA-256", () => {
  test("executes UC-31 micro-delta adjustment, UC-24 payroll split, and UC-36 appraisal upload", async ({ page }) => {
    const adjustmentBodies: Array<Record<string, unknown>> = [];
    const journalBodies: Array<Record<string, unknown>> = [];
    const valuationBodies: Array<Record<string, unknown>> = [];

    const accounts = [
      { id: "acc-bank", name: "DBS Cash", code: "1001", type: "ASSET", currency: "SGD", is_active: true },
      { id: "acc-salary", name: "Salary Income", code: "4001", type: "INCOME", currency: "SGD", is_active: true },
      { id: "acc-tax", name: "Income Tax Withholding", code: "5101", type: "EXPENSE", currency: "SGD", is_active: true },
      { id: "acc-cpf", name: "Employee CPF Account", code: "1201", type: "ASSET", currency: "SGD", is_active: true },
    ];

    await installApiMocks(page, "u-reconciliation", (pathname) => {
      if (pathname === "/api/reconciliation/stats") {
        return {
          total_transactions: 1,
          matched_transactions: 1,
          unmatched_transactions: 0,
          pending_review: 0,
          auto_accepted: 1,
          match_rate: 100.0,
          score_distribution: { "90-100": 1 },
        };
      }
      if (pathname === "/api/reconciliation/pending") return { items: [], total: 0 };
      if (pathname === "/api/reconciliation/unmatched") return { items: [], total: 0 };
      if (pathname === "/api/reconciliation/review-queue") {
        return { pending_matches: [], consistency_checks: [], has_unresolved_checks: false };
      }
      if (pathname === "/api/reconciliation/consistency-checks") return { items: [], total: 0 };
      if (pathname === "/api/accounts") return { items: accounts, total: accounts.length };
      if (pathname === "/api/journal-entries") return { items: [], total: 0 };
      if (pathname === "/api/pricing/manual-valuations") return { items: [], total: 0 };
      if (pathname === "/api/statements") return { items: [], total: 0 };
      if (pathname === "/api/portfolio/holdings") return { items: [], total: 0, total_market_value: "0.00", currency: "SGD" };
      if (pathname === "/api/portfolio/summary") return { total_market_value: "0.00", total_cost_basis: "0.00", unrealized_pnl: "0.00", holdings_count: 0, currency: "SGD" };
      return {};
    });

    await page.route("**/api/reconciliation/adjustments", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        adjustmentBodies.push(body);
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            account_id: body.account_id,
            bank_balance: body.bank_balance,
            book_balance: body.book_balance,
            difference: "0.02",
            is_gain: true,
            journal_entry_id: "je-adj-1",
          }),
        });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: "{}" });
    });

    await page.route("**/api/journal-entries", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        journalBodies.push(body);
        await route.fulfill({
          status: 201,
          contentType: "application/json",
          body: JSON.stringify({
            id: "je-split-1",
            entry_date: body.entry_date,
            memo: body.memo,
            status: "draft",
            source_type: "manual",
            lines: [],
          }),
        });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [], total: 0 }) });
    });

    await page.route("**/api/pricing/manual-valuations", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        valuationBodies.push(body);
        await route.fulfill({
          status: 201,
          contentType: "application/json",
          body: JSON.stringify({
            id: "val-1",
            user_id: "u-reconciliation",
            component_type: body.component_type,
            liquidity_class: "illiquid",
            as_of_date: body.as_of_date,
            value: body.value,
            currency: body.currency,
            source: body.source,
            valuation_basis: body.valuation_basis,
            notes: body.notes,
            evidence_sha256: body.evidence_sha256,
            provenance: "manual",
            created_at: "2026-06-30T00:00:00Z",
            updated_at: "2026-06-30T00:00:00Z",
          }),
        });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [], total: 0 }) });
    });

    // 1. UC-31: Micro-delta rounding adjustment on /reconciliation
    await gotoReady(page, "/reconciliation?tab=matches");
    await vis(tid(page, "open-reconciliation-adjustment"));
    await tid(page, "open-reconciliation-adjustment").click();
    await vis(tid(page, "reconciliation-adjustment-form"));
    await tid(page, "adjustment-bank-balance").fill("100.02");
    await tid(page, "adjustment-book-balance").fill("100.00");
    await tid(page, "submit-reconciliation-adjustment").click();
    await expect.poll(() => adjustmentBodies.length).toBe(1);
    expect(adjustmentBodies[0]).toMatchObject({
      account_id: "acc-bank",
      bank_balance: "100.02",
      book_balance: "100.00",
    });
    await noHScroll(page);

    // 2. UC-24: Balanced 4-line payroll split entry on /journal
    await gotoReady(page, "/journal");
    await page.getByRole("button", { name: "New Entry" }).click();
    await page.getByPlaceholder("Description").fill("May Payroll Gross-to-Net Split");
    await page.getByRole("button", { name: "+ Add Line" }).click();
    await page.getByRole("button", { name: "+ Add Line" }).click();

    await page.getByLabel("Line 1 account").selectOption("acc-bank");
    await page.getByLabel("Line 1 direction").selectOption("DEBIT");
    await page.getByLabel("Line 1 amount").fill("4000.00");

    await page.getByLabel("Line 2 account").selectOption("acc-salary");
    await page.getByLabel("Line 2 direction").selectOption("CREDIT");
    await page.getByLabel("Line 2 amount").fill("5000.00");

    await page.getByLabel("Line 3 account").selectOption("acc-tax");
    await page.getByLabel("Line 3 direction").selectOption("DEBIT");
    await page.getByLabel("Line 3 amount").fill("400.00");

    await page.getByLabel("Line 4 account").selectOption("acc-cpf");
    await page.getByLabel("Line 4 direction").selectOption("DEBIT");
    await page.getByLabel("Line 4 amount").fill("600.00");

    await expect(page.getByText("✓ Balanced in SGD")).toBeVisible();
    await page.getByRole("button", { name: /Create Draft/i }).click();
    await expect.poll(() => journalBodies.length).toBe(1);
    expect((journalBodies[0].lines as unknown[]).length).toBe(4);
    await noHScroll(page);

    // 3. UC-36: Appraisal file upload + SHA-256 preview on /upload GuidedEvidenceForm
    const pdfBytes = Buffer.from("%PDF-1.4 property appraisal 950000");
    const expectedSha = createHash("sha256").update(pdfBytes).digest("hex");

    await gotoReady(page, "/upload");
    await page.getByText("Manual records", { exact: true }).click();
    const fileInput = tid(page, "evidence-file-upload");
    await fileInput.scrollIntoViewIfNeeded();
    await page.getByLabel("Source class").selectOption("property_statement");
    await page.getByLabel("Value / amount").fill("950000");
    await page.getByLabel("Source label").fill("Marina Condo Valuation");
    await fileInput.setInputFiles({
      name: "marina-appraisal.pdf",
      mimeType: "application/pdf",
      buffer: pdfBytes,
    });
    await expect(tid(page, "evidence-sha256-preview")).toContainText(expectedSha);
    await page.getByRole("button", { name: /Save evidence/i }).click();
    await expect.poll(() => valuationBodies.length).toBe(1);
    expect(valuationBodies[0].evidence_sha256).toBe(expectedSha);
    await noHScroll(page);
  });
});
