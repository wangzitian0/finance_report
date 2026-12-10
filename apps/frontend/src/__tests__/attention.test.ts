// @vitest-environment node
import { expect, it } from "vitest";
import { buildAttentionItems, type AttentionSources } from "@/lib/workflow/attention";
const E = expect;
const stats = (unmatched_transactions = 5, pending_review = 3) => ({
  total_transactions: 100,
  matched_transactions: 80,
  unmatched_transactions,
  pending_review,
  auto_accepted: 70,
  match_rate: 80,
  score_distribution: {},
});
const src: AttentionSources = {
  statements: [
    {
      id: "ok",
      original_filename: "ok.pdf",
      status: "parsed",
      confidence_score: 90,
      balance_validated: true,
    },
    {
      id: "bad",
      original_filename: "bad.pdf",
      status: "parsed",
      confidence_score: 88,
      balance_validated: false,
    },
    { id: "ap", original_filename: "a.pdf", status: "approved" },
  ],
  stats: stats(),
  processing: [{ days_outstanding: 9 }, { days_outstanding: 2 }] as any,
};
it("attention", () => {
  const items = buildAttentionItems(src),
    byId = Object.fromEntries(items.map((i) => [i.id, i]));
  E(items.map((i) => i.id)).toEqual([
    "reconciliation:unmatched",
    "processing:stalled",
    "statement:bad",
    "reconciliation:pending",
    "statement:ok",
  ]);
  E(items.map((i) => i.confidence)).toEqual(
    [...items.map((i) => i.confidence)].sort((a, b) => a - b),
  );
  E([
    byId["statement:bad"].href,
    byId["reconciliation:pending"].href,
    byId["reconciliation:unmatched"].href,
    byId["processing:stalled"].href,
  ]).toEqual([
    "/statements/bad",
    "/reconciliation?tab=matches",
    "/reconciliation?tab=unmatched",
    "/upload",
  ]);
  for (const i of items) E(i.reason.length).toBeGreaterThan(20);
  E(byId["statement:bad"].reason).toMatch(/balance/i);
  E(byId["statement:bad"].reason).not.toBe(byId["statement:ok"].reason);
  E(byId["reconciliation:unmatched"].reason).toMatch(/no matching ledger/i);
  const unm = (firstUnmatched: AttentionSources["firstUnmatched"], n: number) =>
    buildAttentionItems({ ...src, stats: stats(n), firstUnmatched }).find(
      (i) => i.kind === "unmatched_transactions",
    )!;
  E(unm({ description: "PayNow 4471" }, 1)).toMatchObject({
    title: "PayNow 4471",
    detail: "1 unmatched transaction · no ledger match yet",
    href: "/reconciliation?tab=unmatched",
    confidence: 0,
  });
  E(unm({ description: "  PayNow 4471 " }, 3)).toMatchObject({
    title: "PayNow 4471 and 2 more",
    detail: "3 unmatched transactions · no ledger match yet",
  });
  for (const row of [
    null,
    undefined,
    { description: "" },
    { description: null },
  ])
    E(unm(row, 2)).toMatchObject({
      title: "2 unmatched transactions",
      detail: "No ledger match yet",
    });
  E(
    buildAttentionItems({
      statements: [{ id: "a", original_filename: "a.pdf", status: "approved" }],
      stats: stats(0, 0),
      processing: [],
    }),
  ).toEqual([]);
  const readinessItems = buildAttentionItems({
    readiness: {
      state: "blocked",
      blockers: [
        {
          code: "statement_continuity_gap",
          label: "Statement continuity gap",
          reason: "Missing intermediate statement month(s): 2025-02.",
          action_href: "/upload?month=2025-02",
        },
      ],
    },
  });
  E(readinessItems).toEqual([
    {
      id: "readiness:statement_continuity_gap",
      kind: "report_readiness_blocker",
      title: "Statement continuity gap",
      detail: "Report package blocker",
      reason: "Missing intermediate statement month(s): 2025-02.",
      confidence: 0,
      href: "/upload?month=2025-02",
    },
  ]);
  const fxAndTransferBlockers = buildAttentionItems({
    readiness: {
      state: "blocked",
      blockers: [
        {
          code: "missing_fx_rates",
          label: "Missing FX rates",
          reason: "Missing FX rates block complete restatement: USD/SGD.",
          action_href: "/reports?tab=package",
        },
        {
          code: "unpaired_transfers_in_transit",
          label: "Unpaired transfers in transit",
          reason: "Pending transfers remain in Processing (1199).",
          action_href: "/reconciliation?tab=matches",
        },
      ],
    },
  });
  E(fxAndTransferBlockers.map((i) => i.id)).toEqual([
    "readiness:missing_fx_rates",
    "readiness:unpaired_transfers_in_transit",
  ]);
});
