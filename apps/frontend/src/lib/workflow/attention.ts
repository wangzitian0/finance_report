// What needs the person, as one list: files that are not in the books, payers that nobody
// has named and blockers of the report package.

import type { Schemas } from "@/lib/api-schema";
import { NEEDS_YOU_HREF } from "@/lib/workflow/attentionNavigation";

export type AttentionKind =
  | "waiting_file"
  | "payers_to_confirm"
  | "report_readiness_blocker";

export interface AttentionItem {
  /** Stable id so the list can dedupe/key without re-sync churn. */
  id: string;
  kind: AttentionKind;
  title: string;
  detail: string;
  /** Why the item is here, in plain words. */
  reason: string;
  /** Deep-link to the surface where the user can act on this item. */
  href: string;
}

export interface AttentionReadinessSource {
  state?: string | null;
  blockers?: Array<{
    code: string;
    label?: string | null;
    reason?: string | null;
    action_href?: string | null;
    severity?: string | null;
  }> | null;
}

export interface AttentionSources {
  statements?: Array<{
    id: string;
    status: string;
    original_filename: string;
  }> | null;
  /** The payers whose money nobody knows the purpose of, most money first. */
  payers?: Schemas["PayerListResponse"] | null;
  /** Authoritative readiness blockers published by reporting (`PackageAssembler`). */
  readiness?: AttentionReadinessSource | null;
}

/** Files first: their rows are in no report yet. Then payers, then blockers. */
export function buildAttentionItems(
  sources: AttentionSources,
): AttentionItem[] {
  const items: AttentionItem[] = [];

  for (const statement of sources.statements ?? []) {
    if (statement.status !== "parsed") continue;
    items.push({
      id: `statement:${statement.id}`,
      kind: "waiting_file",
      title: statement.original_filename,
      detail: "Not in the books",
      reason: "This file was read, but it is not in the books yet. Its page says why.",
      href: `/statements/${statement.id}`,
    });
  }

  // Money that is in the reports as "To Confirm": its text does not say what it was.
  const payers = sources.payers;
  if (payers && payers.total > 0) {
    const first = payers.items[0].text;
    items.push({
      id: "book:payers",
      kind: "payers_to_confirm",
      title: payers.total > 1 ? `${first} and ${payers.total - 1} more` : first,
      detail: `${payers.total} payer${payers.total > 1 ? "s" : ""} to confirm`,
      reason: "The statement does not say what this money was. One answer covers every row of the payer.",
      href: NEEDS_YOU_HREF,
    });
  }

  if (sources.readiness?.state === "blocked") {
    for (const blocker of sources.readiness.blockers ?? []) {
      // What a file leaves open holds no report back.
      if (blocker.severity === "open") continue;
      const reason =
        blocker.reason?.trim() ||
        "An authoritative reporting invariant blocks package readiness.";
      items.push({
        id: `readiness:${blocker.code}`,
        kind: "report_readiness_blocker",
        title: blocker.label?.trim() || blocker.code,
        detail: "Report package blocker",
        reason,
          href: blocker.action_href?.trim() || "/reports?tab=package",
      });
    }
  }

  return items;
}
