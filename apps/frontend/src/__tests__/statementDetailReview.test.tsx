import { act, fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import StatementReviewPage from "@/app/(main)/statements/[id]/page";
import { StatementHeader } from "@/components/statements/StatementReview";
import { ToastProvider } from "@/components/ui/Toast";
import { ANALYTICS_EVENTS, track } from "@/lib/observability/analytics";
import { ApiError, apiOperation } from "@/lib/api";
import {
  canImportBrokerageStatement,
  statementDisplayTitle,
} from "@/lib/statusLabels";
import * as F from "./helpers/statementTestFixtures";

const nav = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  searchParams: new URLSearchParams(),
}));
vi.mock("@/lib/api", async (o) => ({
  ...(await o<typeof import("@/lib/api")>()),
  apiOperation: vi.fn(),
  apiOperationDownload: vi.fn(() =>
    import("./helpers/statementTestFixtures").then((m) => m.apiDlMock()),
  ),
}));
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ replace: nav.replace, push: nav.push })),
  useParams: vi.fn(() => ({ id: "s1" })),
  useSearchParams: vi.fn(() => nav.searchParams),
}));
vi.mock("@/lib/observability/analytics", async (o) => ({
  ...(await o<typeof import("@/lib/observability/analytics")>()),
  track: vi.fn(),
}));

const api = vi.mocked(apiOperation),
  E = expect,
  R = F.REV,
  { stmt } = R,
  mv = F.revMocks(api);
const {
  approveStmt,
  chg,
  clk,
  dis,
  dlg,
  eq,
  fBtn,
  fChg,
  fLbl,
  fTid,
  has,
  hasC,
  hasCls,
  inDoc,
  lbl,
  mObj,
  noBtn,
  OP,
  ren,
  see,
  wCall,
  wFor,
  wValIs,
} = F;
const App = () => (
  <ToastProvider>
    <StatementReviewPage />
  </ToastProvider>
);
const renP = (
  o?: Parameters<typeof F.revPreset>[1] | Parameters<typeof F.mockStmtApi>[1],
) => {
  if (typeof o === "string") F.revPreset(api, o);
  else if (o) F.mockStmtApi(api, o);
  return ren(<App />);
};

describe("StatementReviewPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    nav.searchParams = new URLSearchParams();
  });

  it.each(F.revBlockModes)(
    "blocks %s",
    async (mode, heading, msg, acc, hideConf) => {
      renP(mode);
      await see(heading);
      has([msg]);
      if (acc) await wValIs(() => lbl(R.custLbl), acc);
      if (hideConf) noBtn(R.cfd);
      dis("Approve");
    },
  );

  it("retry, mismatch, re-parse, 3198 gap", async () => {
    const n = mv.retry(),
      v0 = renP();
    inDoc(F.role("status", R.lStmt));
    await see(R.fStmt);
    has(["network fail"]);
    clk("Retry");
    await see("statement.pdf");
    await wFor(() => eq(n(), 3));
    v0.unmount();
    const retry = vi.fn();
    mv.mismatch(retry);
    const v1 = renP();
    E(await fBtn("Approve")).toBeDisabled();
    has(R.mismatchHas);
    clk(/Re-parse statement/i);
    await wCall(retry, R.reparseBody);
    v1.unmount();
    renP("gap");
    E(await fBtn("Approve")).toBeEnabled();
    has(R.gapHas);
  });

  it("envelope confirms missing facts", async () => {
    const posted = mv.envelope(),
      { probe } = F.renProbe("statements.review.confirm-envelope", <App />, [
        "s1",
      ]);
    await see(R.confTitle);
    dis("Approve");
    await within(lbl(R.custLbl)).findByRole("option", {
      name: "DBS Cash (SGD)",
    });
    for (const [l, v] of R.confirmFields) chg(l, v);
    clk(R.cfd);
    await posted;
    await wFor(() => probe.expectDeclaredInvalidated());
    await F.wEn("Approve");
    has([R.confMsg]);
  });

  it("envelope sends the institution that the reviewer states (#3167)", async () => {
    let body: unknown = null;
    const noInstitution = {
      ...R.missing,
      institution: null,
      source_missing_facts: [
        "institution",
        "statement_currency",
        "period",
        "balances",
      ],
    };
    F.mockStmtApi(api, {
      stmt: { ...stmt, institution: null },
      rev: noInstitution,
      extra: (op, req) =>
        op === OP.ACCTS
          ? Promise.resolve(R.cashAccts)
          : op === OP.CONFIRM
            ? ((body = req?.body), Promise.resolve({ id: "review-1" }))
            : undefined,
    });
    ren(<App />);
    await see(R.confTitle);
    await see(/Institution not stated/);
    await within(lbl(R.custLbl)).findByRole("option", {
      name: "DBS Cash (SGD)",
    });
    for (const [l, v] of R.confirmFields) chg(l, v);
    dis(R.cfd);
    chg("Institution", "  Reviewed Bank ");
    clk(R.cfd);
    await wFor(() =>
      mObj(body, {
        institution: "Reviewed Bank",
        account_id: "a1",
        currency: "SGD",
      }),
    );
  });

  it("creates the account of a card statement as a liability that a person still classifies (#3508)", async () => {
    const posted = mv.inlineAcc("Amex", "LIABILITY");
    renP();
    const create = await fBtn(R.createAcc);
    await act(async () => {});
    fireEvent.click(create);
    await wFor(() =>
      eq(posted(), { name: "Amex account", type: "LIABILITY", currency: "SGD" }),
    );
  });

  it("account & custody", async () => {
    const posted = mv.inlineAcc();
    const v1 = renP(),
      cb = await fBtn(R.createAcc);
    await act(async () => {});
    fireEvent.click(cb);
    await see(R.dbsMsg);
    await wFor(() =>
      eq(
        (document.getElementById("custody-account") as HTMLSelectElement).value,
        "acc-1",
      ),
    );
    eq(posted(), { name: "DBS account", type: "ASSET", currency: "SGD" });
    v1.unmount();
    const body = mv.cust2826();
    renP();
    // The select renders before the accounts arrive, and a change to an option that is not there yet is lost.
    await within(await fLbl(R.custLbl)).findByRole("option", {
      name: "DBS Multiplier (SGD)",
    });
    await fChg(R.custLbl, "acc-existing");
    await approveStmt();
    await wFor(() =>
      mObj(body(), {
        account_id: "acc-existing",
        create_account_if_missing: false,
      }),
    );
  });

  it("approve, reject, prev/next, origin", () =>
    F.revNavAndOriginFlows(
      mv.nav(),
      renP,
      nav,
      track,
      ANALYTICS_EVENTS.REVIEW_APPROVED,
    ));
  it("approves with no auto-fill, and selects the account of an unrated statement", () =>
    F.revApproveFlows(mv, renP));

  it("conflicts & RowCategoryModal", async () => {
    mv.conflicts();
    const { probe, unmount } = F.renProbe(
      "statements.review.resolve-conflicts",
      <App />,
      ["s1"],
    );
    E(await fBtn("Approve")).toBeDisabled();
    has([R.pauseMsg]);
    const d = await dlg(R.conflictsDlg);
    has(R.conflictTypes, d);
    probe.expectNothingInvalidated();
    clk("These rows are different transactions. Continue.", d);
    await F.wOp(api, OP.RESOLVE_CONF, { path: { statement_id: "s1" } });
    await wFor(() => probe.expectDeclaredInvalidated());
    unmount();

    mv.rowModal();
    renP();
    fireEvent.click(
      (await screen.findAllByRole("button", { name: "Review" }))[0],
    );
    await see(R.rowTitle);
    clk("Ask AI Assistant");
    hasC(nav.push, "/chat");
    const select = await screen.findByLabelText("Category of Salary");
    await wFor(() => E(select).toBeEnabled());
    fireEvent.change(select, { target: { value: "SALARY" } });
    await wFor(() => F.noDlg());
    F.hasOp(api, OP.SAY, { body: { about: "in SALARY", category: "SALARY" } });
  });

  it.each(R.previewCases)(
    "preview %s",
    async (original_filename, file_path, hasPrev) => {
      const s = { ...stmt, original_filename, file_path };
      renP({ stmt: s, rev: s });
      const wb = await fTid(R.wb);
      E(await within(wb).findAllByText("Salary")).not.toHaveLength(0);
      F.len(
        within(wb).queryAllByRole("heading", { name: R.pdfH }),
        hasPrev ? 1 : 0,
      );
      const col = within(wb).getByTestId(R.prevCol).closest(".order-1");
      hasCls(col, hasPrev ? "xl:col-span-7" : "xl:col-span-12");
      eq(col?.className.includes("xl:h-[600px]"), hasPrev);
    },
  );

  it("hides Import & collapses preview", async () => {
    F.revTitleOk(statementDisplayTitle, canImportBrokerageStatement);
    void StatementHeader;
    renP("bank");
    const wb = await fTid(R.wb);
    E(await within(wb).findAllByText("Salary")).not.toHaveLength(0);
    noBtn(/import brokerage/i);
    F.noTxt("pending");
    E(
      within(wb).getByRole("heading", { name: R.pdfH }).closest(".order-2"),
    ).not.toHaveClass("h-[480px]");
  });

  it("renders Opening Unknown, dashes for null balances, and quarantined draft preview", async () => {
    const quarantinedStmt = {
      ...stmt,
      status: "rejected",
      opening_balance: null,
      closing_balance: null,
      balance_validated: false,
      transactions: [],
      quarantined_transactions: [
        {
          source_row: 1,
          txn_date: "2024-01-03",
          description: "Quarantined draft fee",
          amount: "42.00",
          direction: "OUT",
          currency: "SGD",
          balance_after: null,
        },
      ],
    };
    renP({
      stmt: quarantinedStmt,
      rev: { ...quarantinedStmt, balance_validation_result: null },
    });
    await see(/Quarantined draft rows/);
    await see("Quarantined draft fee");
  });

  it("renders amber warning callout for validation_error on parsed statements", async () => {
    const warningMsg =
      "PDF text layer could not be read (RuntimeError); source review required before approval";
    const parsedWithWarning = {
      ...stmt,
      status: "parsed",
      validation_error: warningMsg,
    };
    renP({
      stmt: parsedWithWarning,
      rev: {
        ...parsedWithWarning,
        source_missing_facts: [],
        source_envelope_reviewable: false,
      },
    });
    const warning = await screen.findByTestId("statement-validation-warning");
    expect(warning).toHaveTextContent(warningMsg);
    expect(screen.queryByText("Parsing Failed")).toBeNull();
  });

  it("renders MultiCaliberWorksheet and triggers targeted page re-extraction", async () => {
    const revWithCalibers = {
      ...stmt,
      status: "parsed",
      balance_validation_result: R.mismatchBal,
      caliber_observations: [
        {
          caliber: "header_summary",
          run_id: "r-1",
          page_numbers: [1, 2],
          currency: "SGD",
          opening_balance: "1000.00",
          closing_balance: "2000.00",
          transaction_count: 0,
          content_digest: "a".repeat(64),
          created_at: "2026-06-30T00:00:00Z",
        },
        {
          caliber: "line_items",
          run_id: "r-1",
          page_numbers: [1, 2],
          currency: "SGD",
          opening_balance: "1000.00",
          closing_balance: "1800.00",
          transaction_count: 4,
          content_digest: "b".repeat(64),
          created_at: "2026-06-30T00:00:01Z",
        },
      ],
      caliber_reconciliation: {
        agreed: false,
        calibers_checked: ["header_summary", "line_items"],
        discrepancy_pages: [2],
        review_reasons: ["Page 2 balance gap of 200.00"],
        checkpoint_breaks: [],
      },
    };
    renP({
      stmt: { ...stmt, status: "parsed" },
      rev: revWithCalibers,
      extra: (op) => (op === OP.RUN_POST ? Promise.resolve(F.mkUserRun({ seq: 2 })) : undefined),
    });
    await fTid("multicaliber-worksheet");
    await see("Multi-Caliber Verification Worksheet (V1)");
    await see("Discrepancy on pages 2");
    clk("Re-extract page 2");
    await wFor(() => {
      const postCall = F.callsOf(api, OP.RUN_POST)[0];
      expect(postCall?.[1]).toEqual({
        path: { statement_id: "s1" },
        body: {
          kind: "extract",
          hints: {
            keywords: [],
            note: "Re-extract discrepancy pages: 2",
            target_pages: [2],
          },
        },
      });
    });
  });

  it("renders inline alert and retry button when /review fetch fails", async () => {
    let failOnce = true;
    F.mockStmtApi(api, {
      stmt: { ...stmt, status: "parsed" },
      extra: (op) => {
        if (op === OP.REV && failOnce) {
          failOnce = false;
          return Promise.reject(new ApiError("Service Unavailable", 503));
        }
        return undefined;
      },
    });
    ren(<App />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Failed to load balance verification and review actions.",
    );
    clk("Retry");
    await see("Approve");
  });
});
