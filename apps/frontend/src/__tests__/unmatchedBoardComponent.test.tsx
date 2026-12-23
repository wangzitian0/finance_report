import { fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, it, vi } from "vitest";
import UnmatchedBoard, { compatibleAccountTypes, isReviewedDispositionComplete } from "@/components/reconciliation/UnmatchedBoard";
import { apiOperation } from "@/lib/api";
import * as F from "./helpers/statementTestFixtures";

const nav = vi.hoisted(() => ({ searchParams: new URLSearchParams() }));
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => nav.searchParams }));

const api = vi.mocked(apiOperation), U = F.UNM, S = F.unmSeq, P = () => <UnmatchedBoard />;
const { chg, clk, cN, dis, eq, fBtn, inDoc, lbl, noDlg, OP, ren, see, unmDlg, unmFill, valIs, wCall, wFor } = F;
const load = () => F.mockApiSeq(api, ...S.scoped.slice(0, 2));

describe("UnmatchedBoard", () => {
  beforeEach(() => { api.mockReset(); nav.searchParams = new URLSearchParams(); vi.stubGlobal("localStorage", F.memStorage()); });

  it("create & post", async () => {
    nav.searchParams = new URLSearchParams("statement_id=s1"); F.mockApiSeq(api, ...S.s1);
    ren(<P />); await unmFill();
    const d = unmDlg("Create counter account", U.exp.name); valIs(within(d).getByLabelText("Type *"), "EXPENSE");
    clk(U.createAcc, d); await wFor(() => noDlg()); cN(api, 3);
    for (const [l, v] of [[U.tt, "expense"], [U.rc, "DINING"], [U.rr, "Receipt reviewed."], [U.ca, ""]]) valIs(lbl(l), v);
    dis(U.postBtn); chg(U.ca, U.exp.id); clk(U.postBtn);
    await wCall(api, OP.UNM_POST, { path: { txn_id: "u1" }, body: U.postBody });
  });

  it("reconciliation disposition errors, incompatible accounts, and coexistence", () => F.unmErrCoexistFlows(api, <P />));

  it("compatibility, completeness, flags, error", async () => {
    for (const [k, exp] of U.compat) eq(compatibleAccountTypes(k), exp);
    for (const [i, a, c, r, ok] of U.disp) eq(isReviewedDispositionComplete(i, a, c, r), ok);

    localStorage.setItem("finance-unmatched-flagged", JSON.stringify([U.item.id])); load();
    const v1 = ren(<P />); inDoc(await fBtn("Unflag local")); F.has(["Flagged locally"]);
    clk("Hide locally"); await wFor(() => F.len(screen.queryAllByText("Card payment"), 0)); v1.unmount();

    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    vi.stubGlobal("localStorage", F.unmBadLs()); load(); const v2 = ren(<P />); fireEvent.click(await fBtn("Flag local"));
    inDoc(F.btn("Unflag local")); cN(warn, 2); warn.mockRestore(); v2.unmount();

    api.mockRejectedValueOnce(new Error(U.unavailErr)); ren(<P />); await see(U.unavailErr);
  });

  it("disposition, transfer/unknown, scoped, Decimal", () => F.unmMultiScopedFlows(api, <P />, nav));

  it("refreshes list before invalidating ledger-derived queries on post", async () => {
    const qcMod = await import("@/lib/queryClient");
    let callsAtInvalidate: string[] = [];
    const invSpy = vi.spyOn(qcMod, "invalidateLedgerDerivedQueries").mockImplementation(async () => {
      callsAtInvalidate = api.mock.calls.map((c) => c[0]);
    });
    nav.searchParams = new URLSearchParams("statement_id=s1");
    F.mockApiSeq(api, ...S.s1);
    ren(<P />);
    await unmFill();
    clk(U.createAcc, unmDlg("Create counter account", U.exp.name));
    await wFor(() => noDlg());
    chg(U.ca, U.exp.id);
    clk(U.postBtn);
    await wFor(() => F.len(invSpy.mock.calls, 1));
    const refreshCalls = callsAtInvalidate.filter((op) => op.includes("unmatched"));
    if (refreshCalls.length < 2) {
      throw new Error(`Expected initial + refresh unmatched calls before invalidate, got: ${callsAtInvalidate.join(", ")}`);
    }
    invSpy.mockRestore();
  });

  it("preserves inline-created counter account and awaits refresh before retiring posted row", async () => {
    const secondOut = { ...U.item, id: "u2", description: "Utility bill" };
    const staleAccounts = F.deferred<{ items: (typeof U.exp)[]; total: number }>();
    const staleUnmatched = F.deferred<{ items: (typeof U.item)[]; total: number }>();
    let unmatchedCalls = 0;
    let accountCalls = 0;

    api.mockImplementation((async (op: string) => {
      if (op === OP.UNM_LIST) {
        unmatchedCalls += 1;
        if (unmatchedCalls === 1) return { items: [U.item, secondOut], total: 2 };
        return staleUnmatched.promise;
      }
      if (op === OP.ACCTS) {
        accountCalls += 1;
        if (accountCalls === 1) return { items: [U.exp], total: 1 };
        return staleAccounts.promise;
      }
      if (op === OP.UNM_POST) return U.je;
      if (op === OP.ACCT_POST) return U.secAcc;
      throw new Error(`Unexpected op ${op}`);
    }) as never);

    ren(<P />);
    await unmFill("expense", U.exp.id);
    clk(U.postBtn);
    await wFor(() => eq(unmatchedCalls, 2));

    F.gt(screen.queryAllByText("Card payment").length, 0);

    clk(U.createAcc, unmDlg("+ Create counter account", U.secAcc.name));
    await wFor(() => noDlg());
    inDoc(within(lbl(U.ca)).getByRole("option", { name: new RegExp(U.secAcc.name) }));

    staleUnmatched.resolve({ items: [secondOut], total: 1 });
    staleAccounts.resolve({ items: [U.exp], total: 1 });

    await wFor(() => F.len(screen.queryAllByText("Card payment"), 0));
    await F.fChg(U.tt, "expense");
    inDoc(within(lbl(U.ca)).getByRole("option", { name: new RegExp(U.secAcc.name) }));
  });

  it("splits one row over a loan and an interest account that add up to it exactly", async () => {
    const row = { ...U.item, amount: "2000.00", description: "Loan instalment" };
    const loan = { id: "loan-1", name: "HDB Loan", type: "LIABILITY", currency: "SGD", is_active: true };
    const interest = { id: "interest-1", name: "Loan Interest", type: "EXPENSE", currency: "SGD", is_active: true };
    api.mockImplementation((async (op: string) => {
      if (op === OP.UNM_LIST) return { items: [row], total: 1 };
      if (op === OP.ACCTS) return { items: [loan, interest], total: 2 };
      if (op === OP.UNM_POST) return U.je;
      throw new Error(`Unexpected op ${op}`);
    }) as never);

    ren(<P />);
    await F.fClk("Split into parts");
    chg("Part 1 type", "loan_principal");
    chg("Part 1 account", loan.id);
    chg("Part 1 amount", "1200.00");
    chg("Part 2 type", "loan_interest");
    chg("Part 2 account", interest.id);
    chg("Part 2 report category", "Mortgage");
    chg("Review rationale", "Lender letter.");
    chg("Part 2 amount", "799.99");
    F.has(["Left to allocate: SGD 0.01"]);
    dis(U.postBtn);
    chg("Part 2 amount", "800.005");
    dis(U.postBtn);
    chg("Part 2 amount", "800.00");
    F.has(["Left to allocate: SGD 0.00"]);
    clk(U.postBtn);
    await wCall(api, OP.UNM_POST, {
      path: { txn_id: "u1" },
      body: {
        rationale: "Lender letter.",
        legs: [
          { account_id: loan.id, intent: "loan_principal", amount: "1200.00" },
          { account_id: interest.id, intent: "loan_interest", amount: "800.00", category: "Mortgage" },
        ],
      },
    });
  });
});
