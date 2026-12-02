import { expect, test } from "@playwright/test";
import { gotoReady, installApiMocks, noHScroll, stmtFixture, tid, transfersSummary, vis } from "./helpers";

test.describe("UC-12 receipt capture and MultiCaliberWorksheet", () => {
  test("uploads receipt image from /upload?mode=receipt and triggers targeted page re-extraction", async ({ page }) => {
    const uploadPayloads: string[] = [];
    const runRequests: Array<Record<string, unknown>> = [];
    const stmt = stmtFixture("stmt-multicaliber", {
      original_filename: "dbs-multipage.pdf",
      status: "parsed",
      stage1_status: "pending_review",
      balance_validated: false,
      validation_error: "Balance discrepancy on page 2",
      transactions: [
        {
          id: "txn-mc-1",
          txn_date: "2026-06-05",
          description: "Salary",
          amount: "5000.00",
          direction: "IN",
          currency: "SGD",
          confidence: "high",
          confidence_tier: "high",
        },
      ],
    });

    await installApiMocks(page, "u-multicaliber", (pathname) => {
      if (pathname === "/api/statements") return { items: [stmt], total: 1 };
      if (pathname === "/api/statements/pending-review") return { items: [stmt], total: 1 };
      if (pathname === "/api/reconciliation/transfers/summary") return transfersSummary();
      if (pathname === "/api/reconciliation/review-queue") {
        return { pending_matches: [], consistency_checks: [], has_unresolved_checks: false };
      }
      if (pathname === "/api/accounts") {
        return { items: [{ id: "acc-1", name: "DBS Cash", type: "ASSET", currency: "SGD", is_active: true }], total: 1 };
      }
      if (pathname === "/api/statements/stmt-multicaliber/review") {
        return {
          ...stmt,
          source_result_digest: "a".repeat(64),
          source_missing_facts: [],
          source_envelope_reviewable: true,
          balance_validation_result: {
            opening_balance: "1000.00",
            closing_balance: "6000.00",
            calculated_closing: "5800.00",
            opening_delta: "0.00",
            closing_delta: "-200.00",
            opening_match: true,
            closing_match: false,
            validated_at: "2026-06-30T00:00:00Z",
          },
          caliber_observations: [
            {
              caliber: "header_summary",
              run_id: "run-1",
              page_numbers: [1, 2],
              currency: "SGD",
              opening_balance: "1000.00",
              closing_balance: "6000.00",
              transaction_count: 0,
              content_digest: "1".repeat(64),
              created_at: "2026-06-30T00:00:00Z",
            },
            {
              caliber: "line_items",
              run_id: "run-1",
              page_numbers: [1, 2],
              currency: "SGD",
              opening_balance: "1000.00",
              closing_balance: "5800.00",
              transaction_count: 1,
              content_digest: "2".repeat(64),
              created_at: "2026-06-30T00:00:01Z",
            },
            {
              caliber: "page_checkpoints",
              run_id: "run-1",
              page_numbers: [1, 2],
              currency: "SGD",
              opening_balance: "1000.00",
              closing_balance: "6000.00",
              transaction_count: 0,
              content_digest: "3".repeat(64),
              created_at: "2026-06-30T00:00:02Z",
            },
          ],
          caliber_reconciliation: {
            agreed: false,
            calibers_checked: ["header_summary", "line_items", "page_checkpoints"],
            header_closing_match: false,
            header_vs_rows_meta_match: true,
            chain_break_index: 1,
            discrepancy_pages: [2],
            review_reasons: ["Page 2 carry-forward mismatch of 200.00"],
            checkpoint_breaks: [{ page_numbers: [2], reason: "carry_forward_mismatch", expected_delta: "200.00" }],
          },
        };
      }
      if (pathname === "/api/statements/stmt-multicaliber/runs") return { items: [], total: 0 };
      if (pathname === "/api/statements/stmt-multicaliber/conflicts") {
        return { duplicates: [], transfer_pairs: [], other_statement_matches: [], resolved: true };
      }
      if (pathname === "/api/statements/stmt-multicaliber") return stmt;
      return {};
    });

    await page.route("**/api/statements", async (route) => {
      if (route.request().method() === "POST") {
        uploadPayloads.push(route.request().postData() ?? "multipart");
        await route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify(stmt) });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [stmt], total: 1 }) });
    });

    await page.route("**/api/statements/stmt-multicaliber/runs", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        runRequests.push(body);
        await route.fulfill({
          status: 202,
          contentType: "application/json",
          body: JSON.stringify({
            id: "run-reextract",
            seq: 2,
            kind: "extract",
            state: "requested",
            actor_kind: "user",
            trigger: "rerun",
            hints: body.hints,
            requested_at: "2026-06-30T00:05:00Z",
          }),
        });
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [], total: 0 }) });
    });

    await gotoReady(page, "/upload?mode=receipt");
    await vis(tid(page, "upload-mode-receipt"));
    await expect(tid(page, "upload-mode-receipt")).toHaveAttribute("aria-selected", "true");
    await tid(page, "uploader-camera-receipt").setInputFiles({
      name: "coffee-receipt.png",
      mimeType: "image/png",
      buffer: Buffer.from("png-receipt-bytes"),
    });
    await page.getByRole("button", { name: /Upload & Parse Statement/i }).click();
    await expect.poll(() => uploadPayloads.length).toBe(1);
    await noHScroll(page);

    await gotoReady(page, "/statements/stmt-multicaliber");
    await vis(tid(page, "multicaliber-worksheet"));
    await vis(tid(page, "caliber-row-header_summary"));
    await vis(tid(page, "caliber-row-line_items"));
    await vis(tid(page, "caliber-row-page_checkpoints"));
    await expect(tid(page, "multicaliber-verdict-badge")).toContainText("Discrepancy on pages 2");
    await tid(page, "reextract-discrepancy-pages").click();
    await expect.poll(() => runRequests.length).toBe(1);
    expect(runRequests[0]).toMatchObject({
      kind: "extract",
      hints: { target_pages: [2] },
    });
    await noHScroll(page);
  });
});
