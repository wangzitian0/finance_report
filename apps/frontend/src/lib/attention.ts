// EPIC-022 PR6 (#864): make confidence a first-class, navigable concept.
//
// Today "what needs my attention" is scattered across statement confidence
// scores, balance validation, reconciliation review, unmatched transactions,
// and stalled processing transfers — each with its own page and vocabulary.
// This module folds those existing read-API signals into one list ranked by
// confidence (lower = more uncertain = higher in the queue), which is exactly
// the low-confidence tail Axiom B says a human should look at.

import type {
  ProcessingPendingItem,
  ReconciliationStatsResponse,
} from "@/lib/types";
import { percentNumberFromPercentValue } from "@/lib/audit/ratio/format";

export type AttentionKind =
  | "statement_review"
  | "reconciliation_review"
  | "unmatched_transactions"
  | "processing_stalled"
  | "report_readiness_blocker";

export interface AttentionItem {
  /** Stable id so the list can dedupe/key without re-sync churn. */
  id: string;
  kind: AttentionKind;
  title: string;
  detail: string;
  /**
   * AC22.11.2 — plain-language explanation of *why* the system flagged this,
   * so the user understands the blocker rather than just seeing a low score.
   */
  reason: string;
  /** 0–100; lower means the system is less sure and the user should look. */
  confidence: number;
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
  }> | null;
}

export interface AttentionSources {
  statements?: Array<{
    id: string;
    status: string;
    confidence_score?: number | null;
    balance_validated?: boolean | null;
    original_filename: string;
  }> | null;
  stats?: ReconciliationStatsResponse | null;
  processing?: ProcessingPendingItem[] | null;
  /** The newest unmatched row. Its description names the unmatched item (#2646). */
  firstUnmatched?: { description?: string | null } | null;
  /** Authoritative readiness blockers published by reporting (`PackageAssembler`). */
  readiness?: AttentionReadinessSource | null;
}

/** A processing transfer is "stuck" once it has been in transit this long. */
export const PROCESSING_STALE_DAYS = 7;

function clampConfidence(value: number): number {
  const percent =
    percentNumberFromPercentValue(String(value), { dp: 0, fallback: 0 }) ?? 0;
  return Math.max(0, Math.min(100, percent));
}

/**
 * Fold the available attention signals into a single list, sorted by ascending
 * confidence (the most uncertain items first). Ties break by id for a stable
 * order across re-syncs.
 */
export function buildAttentionItems(
  sources: AttentionSources,
): AttentionItem[] {
  const items: AttentionItem[] = [];

  // Stage 1 — parsed statements awaiting human review. A failed balance check
  // means lower confidence than the raw extraction score alone.
  for (const statement of sources.statements ?? []) {
    if (statement.status !== "parsed") continue;
    const score =
      typeof statement.confidence_score === "number"
        ? statement.confidence_score
        : 0;
    const balanceFailed = statement.balance_validated === false;
    items.push({
      id: `statement:${statement.id}`,
      kind: "statement_review",
      title: statement.original_filename,
      detail: balanceFailed
        ? "Balance needs review"
        : "Parsed — ready to review",
      reason: balanceFailed
        ? "The statement's closing balance didn't reconcile against the parsed transactions, so the extraction may have missed or misread a line."
        : "Parsed from your upload and waiting for you to confirm the entries before they post to the ledger.",
      confidence: clampConfidence(balanceFailed ? Math.min(score, 40) : score),
      href: `/statements/${statement.id}`,
    });
  }

  const stats = sources.stats;

  // Stage 2 — reconciliation matches awaiting review. Confidence tracks the
  // overall match rate for the batch they belong to. `match_rate` is already a
  // 0–100 percentage from the backend (matched / total * 100), not a fraction.
  if (stats && stats.pending_review > 0) {
    items.push({
      id: "reconciliation:pending",
      kind: "reconciliation_review",
      title: `${stats.pending_review} match${stats.pending_review > 1 ? "es" : ""} need review`,
      detail: "Reconciliation review",
      reason:
        "Auto-matched to ledger entries but below the confidence bar to post without a human check — confirm or correct each match.",
      confidence: clampConfidence(stats.match_rate ?? 0),
      // The matches tab of the workbench. `/reconciliation` alone opens Unmatched when a row is
      // unmatched (#2646), so the link names its tab.
      href: "/reconciliation?tab=matches",
    });
  }

  // Unmatched transactions have no ledger match at all — the lowest confidence.
  if (stats && stats.unmatched_transactions > 0) {
    const count = stats.unmatched_transactions;
    const countText = `${count} unmatched transaction${count > 1 ? "s" : ""}`;
    const description = sources.firstUnmatched?.description?.trim();
    items.push({
      id: "reconciliation:unmatched",
      kind: "unmatched_transactions",
      // The row description tells the user which transaction it is, so it leads the title.
      title: description
        ? count > 1
          ? `${description} and ${count - 1} more`
          : description
        : countText,
      detail: description ? `${countText} · no ledger match yet` : "No ledger match yet",
      reason:
        "These transactions have no matching ledger entry at all — either new activity you haven't recorded yet, or a reference the matcher couldn't link.",
      confidence: 0,
      href: "/reconciliation?tab=unmatched",
    });
  }

  // In-transit funds stuck in a processing account past the stale threshold.
  const stalled = (sources.processing ?? []).filter(
    (item) => item.days_outstanding >= PROCESSING_STALE_DAYS,
  );
  if (stalled.length > 0) {
    const oldest = stalled.reduce(
      (max, item) => Math.max(max, item.days_outstanding),
      0,
    );
    items.push({
      id: "processing:stalled",
      kind: "processing_stalled",
      title: `${stalled.length} transfer${stalled.length > 1 ? "s" : ""} stuck in transit`,
      detail: `Oldest ${oldest} days outstanding`,
      reason: `Funds left one account but haven't been confirmed arriving in another for over ${PROCESSING_STALE_DAYS} days — the transfer may need a matching deposit or a manual close.`,
      confidence: 30,
      href: "/upload",
    });
  }

  if (sources.readiness?.state === "blocked") {
    for (const blocker of sources.readiness.blockers ?? []) {
      const reason =
        blocker.reason?.trim() ||
        "An authoritative reporting invariant blocks package readiness.";
      items.push({
        id: `readiness:${blocker.code}`,
        kind: "report_readiness_blocker",
        title: blocker.label?.trim() || blocker.code,
        detail: "Report package blocker",
        reason,
        confidence: 0,
        href: blocker.action_href?.trim() || "/reports?tab=package",
      });
    }
  }

  return items.sort(
    (a, b) => a.confidence - b.confidence || a.id.localeCompare(b.id),
  );
}
