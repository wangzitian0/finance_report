import { within } from "@testing-library/react";
import { beforeEach, describe, it, vi } from "vitest";
import ReconciliationWorkbench from "@/components/reconciliation/Workbench";
import { apiOperation } from "@/lib/api";
import * as F from "./helpers/statementTestFixtures";

const nav = vi.hoisted(() => ({ searchParams: new URLSearchParams() }));
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const showToastMock = vi.fn();
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast: showToastMock }) }));
vi.mock("@/components/reconciliation/UnmatchedBoard", async () => (await import("./helpers/statementTestFixtures")).wbStubMocks.unm());
vi.mock("@/components/reconciliation/Stage2ReviewQueue", async () => (await import("./helpers/statementTestFixtures")).wbStubMocks.s2());
vi.mock("next/navigation", () => ({ useSearchParams: () => nav.searchParams, useRouter: () => ({ replace: vi.fn(), push: vi.fn() }), usePathname: () => "/reconciliation" }));

const api = vi.mocked(apiOperation), W = F.WB, P = () => <ReconciliationWorkbench />;
const { clk, eq, gt, gte, has, hasAttr, inDoc, len, ren, see, txtIs, wCall, wFor } = F;
const nLinks = () => within(F.role("navigation", W.navLbl)).getAllByRole("link");
const wb = (ov?: Parameters<typeof F.mockWbApi>[1]) => F.mockWbApi(api, ov);

describe("ReconciliationWorkbench", () => {
  beforeEach(() => { api.mockReset(); showToastMock.mockReset(); nav.searchParams = new URLSearchParams("tab=matches"); });

  it("stats, anomalies, actions", async () => {
    wb(F.wbPresets.anom); const v1 = ren(<P />);
    gt((await F.fAllTxt("Transfer")).length, 0); await see("Score 88"); has(W.hdr); await see(W.anomTitle);
    await wFor(() => {
      const h = Array.from(document.querySelectorAll("[style]")).map((el) => (el as HTMLElement).style.height);
      gte(h.filter((x) => x === "0%").length, 2); gte(h.filter((x) => x.endsWith("%") && x !== "0%").length, 2);
    });
    v1.unmount();

    wb(); ren(<P />); await see("Rent");
    for (const [b, op, payload] of W.actions) { clk(b); await wCall(api, op, payload); }
  });

  it("failures, refresh, links", () => F.wbErrRefreshLinksFlows(api, <P />));

  it("shows the gap that kept a match from auto-accept to the cent", async () => {
    const match = { ...W.match, match_score: 84, score_breakdown: { amount: 100, amount_gap: "0.01" } };
    wb({ pending_review_queue_reconciliation_pending_get: () => Promise.resolve({ items: [match] }) });
    ren(<P />);
    await see("0.01");
    has(["amount gap", "100.0"]);
  });

  it.each(W.inv)(" %s", async (flow, btnName, op, payload) => {
    wb(); const { probe } = F.renProbe(flow, <P />);
    await see("Rent"); probe.expectNothingInvalidated(); clk(btnName);
    await wCall(api, op, payload); await wFor(() => probe.expectDeclaredInvalidated());
  });

  it.each(W.tabs)(" %s", (query, activeTab, content) => {
    wb(); nav.searchParams = new URLSearchParams(query); ren(<P />); const ls = nLinks();
    eq(ls.map((l) => l.getAttribute("href")), W.hrefs);
    const cur = ls.filter((l) => l.getAttribute("aria-current") === "page");
    len(cur, 1); txtIs(cur[0], activeTab); has([content]);
    if (query.includes("run_id=run-42")) hasAttr(F.tid("mock-review-queue"), "data-run-id", "run-42");
  });

  it.each(W.defs)(" %s (%i)", async (query, unm, activeTab, content) => {
    const w = F.wbPresets.waitStat(); wb(w.ov); nav.searchParams = new URLSearchParams(query); ren(<P />);
    len(nLinks().filter((l) => l.getAttribute("aria-current") === "page"), 0);
    inDoc(F.role("status", "Loading reconciliation"));
    w.resolve({ ...W.stats, unmatched_transactions: unm, matched_transactions: 5 - unm, pending_review: 0 });
    await see(content); const cur = nLinks().filter((l) => l.getAttribute("aria-current") === "page");
    len(cur, 1); txtIs(cur[0], activeTab);
  });

  it("UC-31 micro-delta adjustment modal submits POST /reconciliation/adjustments and invalidates", async () => {
    wb({
      list_accounts_accounts_get: () => Promise.resolve({ items: [{ id: "acc-1", name: "DBS Cash", currency: "SGD", type: "ASSET", is_active: true }], total: 1 }),
      post_reconciliation_adjustment_reconciliation_adjustments_post: () => Promise.resolve({ account_id: "acc-1", bank_balance: "100.02", book_balance: "100.00", difference: "0.02", is_gain: true, journal_entry_id: "je-1" }),
    });
    const { probe } = F.renProbe("reconciliation.post-adjustment", <P />);
    await see("Rent");
    clk("Micro-Delta Adjustment");
    await wCall(api, "list_accounts_accounts_get", { query: { is_active: true } });
    F.chg("Bank balance", "100.02");
    F.chg("Book balance", "100.00");
    clk("Post Adjustment");
    await wCall(api, "post_reconciliation_adjustment_reconciliation_adjustments_post", {
      body: { account_id: "acc-1", bank_balance: "100.02", book_balance: "100.00", threshold: "0.05" },
    });
    await wFor(() => probe.expectDeclaredInvalidated());
  });
});
