// @vitest-environment node
import { expect, it } from "vitest";
import { buildAttentionItems, type AttentionSources } from "@/lib/workflow/attention";
const E = expect;
const payers = (...texts: string[]) =>
  ({ items: texts.map((text) => ({ text })), total: texts.length }) as NonNullable<AttentionSources["payers"]>;
const src: AttentionSources = {
  statements: [
    {
      id: "ok",
      original_filename: "ok.pdf",
      status: "parsed",
    },
    {
      id: "bad",
      original_filename: "bad.pdf",
      status: "parsed",
    },
    { id: "ap", original_filename: "a.pdf", status: "approved" },
  ],
  payers: payers("PayNow 4471", "CHEQUE 12", "WIRE"),
};
it("attention", () => {
  const items = buildAttentionItems(src),
    byId = Object.fromEntries(items.map((i) => [i.id, i]));
  E(items.map((i) => i.id)).toEqual([
    "statement:ok",
    "statement:bad",
    "book:payers",
  ]);
  E([byId["statement:bad"].href, byId["book:payers"].href]).toEqual([
    "/statements/bad",
    "/audit?tab=needs-you",
  ]);
  for (const i of items) E(i.reason.length).toBeGreaterThan(20);
  E(byId["book:payers"]).toMatchObject({
    kind: "payers_to_confirm",
    title: "PayNow 4471 and 2 more",
    detail: "3 payers to confirm",
  });
  E(buildAttentionItems({ payers: payers("PayNow 4471") })[0]).toMatchObject({
    title: "PayNow 4471",
    detail: "1 payer to confirm",
  });
  E(
    buildAttentionItems({
      statements: [{ id: "a", original_filename: "a.pdf", status: "approved" }],
      payers: payers(),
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
        // What a file leaves open holds no report back, so the list does not repeat it.
        { code: "file_left_open", reason: "a.pdf prints no balance.", action_href: "/statements/ap", severity: "open" },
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
          action_href: "/audit?tab=needs-you",
        },
      ],
    },
  });
  E(fxAndTransferBlockers.map((i) => i.id)).toEqual([
    "readiness:missing_fx_rates",
    "readiness:unpaired_transfers_in_transit",
  ]);
});
