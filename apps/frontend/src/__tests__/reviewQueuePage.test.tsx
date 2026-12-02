import { beforeEach, describe, expect, it, vi } from "vitest";
import { Stage2ReviewQueue } from "@/components/reconciliation/Stage2ReviewQueue";
import { apiOperation } from "@/lib/api";
import * as F from "./helpers/statementTestFixtures";

const replaceSpy = vi.fn();
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
vi.mock("next/navigation", async () => {
  const base = (await import("./helpers/statementTestFixtures")).navReconMock();
  return { ...base, useRouter: () => ({ replace: replaceSpy, push: vi.fn() }) };
});
const api = vi.mocked(apiOperation), S = F.S2P, { clk, has, mkQueue, OP, s2MatchClick, see, wOp } = F;
const mQ = (o: Parameters<typeof F.mockStage2Api>[1]) => (F.mockStage2Api(api, o), F.rRev(<Stage2ReviewQueue />));

describe("Stage2ReviewQueue", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("load", async () => {
    const v1 = mQ({ queue: () => new Promise(() => {}) });
    const heading = F.role("heading", "Review queue");
    expect(heading).toBeInTheDocument();
    expect(heading.tagName).toBe("H1");
    has([S.load]);
    v1.unmount();

    let transientAttempts = 0;
    const vTransient = mQ({
      queue: () => (++transientAttempts === 1 ? Promise.reject(new Error("transient")) : Promise.resolve(S.q)),
    });
    await see("Pending Matches");
    F.eq(transientAttempts, 2);
    vTransient.unmount();

    let n = 0; const v2 = mQ({ queue: () => (++n <= 2 ? Promise.reject(new Error("x")) : Promise.resolve(S.q)) });
    await see(S.loadErr); clk("Retry"); await see("Pending Matches"); F.eq(n, 3); v2.unmount();
    mQ({ queue: mkQueue({ pending_matches: [] }) }); await see("No pending checks"); has(["No pending matches"]); F.hasOp(api, OP.S2_CHK, S.chkQuery);
    expect(replaceSpy).not.toHaveBeenCalled();
  });

  it("409", async () => {
    const v1 = mQ({ queue: mkQueue({ consistency_checks: [S.dup], has_unresolved_checks: true }), checks: [S.dup] });
    await see(S.blockMsg); F.dis(S.appSel); await F.s2Resolve("Approve", "Looks good"); await wOp(api, OP.S2_RES, S.resReq); v1.unmount();
    mQ({ queue: S.q, extra: (op) => (op === OP.S2_BATCH ? Promise.reject(new Error(S.batchErr)) : undefined) });
    await see("Review queue"); expect(F.qRunId(api)).toBeFalsy();
    await s2MatchClick("Transfer"); clk(S.appSel); F.txtIs(await F.fAlrt(), S.batchErr);
  });

  it.each(S.batch)("%s", async (action, label, res) => {
    mQ({ queue: S.q, extra: (op) => (op === OP.S2_BATCH ? Promise.resolve(res) : undefined) });
    await s2MatchClick("Transfer"); clk(label); await wOp(api, OP.S2_BATCH, { body: { action, match_ids: ["m1"] } });
  });

  it("runs Stage 2 consistency checks and opens micro-delta adjustment dialog", async () => {
    mQ({
      queue: S.q,
      extra: (op) => {
        if (op === "list_statements_statements_get") return Promise.resolve({ items: [{ id: "stmt-99" }], total: 1 });
        if (op === "run_stage2_checks_reconciliation_consistency_checks_runs_post") return Promise.resolve({ items: [], total: 0 });
        if (op === "list_accounts_accounts_get") return Promise.resolve({ items: [{ id: "acc-1", name: "DBS", currency: "SGD", type: "ASSET", is_active: true }], total: 1 });
        return undefined;
      },
    });
    await see("Pending Matches");
    clk("Run Consistency Checks");
    await wOp(api, "run_stage2_checks_reconciliation_consistency_checks_runs_post", { body: { statement_id: "stmt-99" } });
    clk("Micro-Delta Adjustment");
    await see("Micro-Delta Rounding Adjustment");
  });
});
