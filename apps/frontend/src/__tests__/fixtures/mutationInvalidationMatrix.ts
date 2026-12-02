import type { QueryKey } from "@tanstack/react-query";
export interface MutationInvalidationRule {
  flow: string;
  file: string;
  invalidates: readonly QueryKey[];
  noInvalidationReason?: string;
}
export const MUTATION_INVALIDATION_MATRIX: readonly MutationInvalidationRule[] =
  [
    {
      flow: "accounts.delete",
      file: "components/settings/SettingsPanels.tsx",
      invalidates: [["accounts"]],
    },
    {
      flow: "statements.review.approve",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-review"], ["pending-statements"]],
    },
    {
      flow: "statements.review.reject",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-review"], ["pending-statements"]],
    },
    {
      flow: "statements.review.resolve-conflicts",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-conflicts"]],
    },
    {
      flow: "statements.review.confirm-envelope",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-review"]],
    },
    {
      flow: "statements.review.create-custody-account",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-review-custody-accounts"]],
    },
    {
      flow: "statements.runs.run-again",
      file: "app/(main)/statements/[id]/page.tsx",
      invalidates: [["statement-runs"], ["statement-review"]],
    },
    {
      flow: "reconciliation.run",
      file: "components/reconciliation/Workbench.tsx",
      invalidates: [["reconciliation"]],
    },
    {
      flow: "reconciliation.accept-match",
      file: "components/reconciliation/Workbench.tsx",
      invalidates: [["reconciliation"]],
    },
    {
      flow: "reconciliation.reject-match",
      file: "components/reconciliation/Workbench.tsx",
      invalidates: [["reconciliation"]],
    },
    {
      flow: "reconciliation.batch-accept",
      file: "components/reconciliation/Workbench.tsx",
      invalidates: [["reconciliation"]],
    },
    {
      flow: "reconciliation.post-adjustment",
      file: "components/reconciliation/Workbench.tsx",
      invalidates: [["reconciliation"]],
    },
    {
      flow: "portfolio.price-update",
      file: "components/pricing/PriceUpdateForm.tsx",
      invalidates: [],
      noInvalidationReason:
        "Cache refresh is delegated to the caller's onSuccess prop — the " +
        "embedding page owns which of its queries a price update refreshes.",
    },
    {
      flow: "workflow.event-lifecycle",
      file: "hooks/useWorkflowStatus.ts",
      invalidates: [
        ["workflow", "status"],
        ["workflow", "events"],
      ],
    },
    {
      flow: "assets.guided-evidence-create",
      file: "components/pricing/GuidedEvidenceForm.tsx",
      invalidates: [["valuation-snapshots"]],
    },
    {
      flow: "portfolio.record-dividend",
      file: "components/portfolio/Holdings.tsx",
      invalidates: [["portfolio-dividends"], ["portfolio-holdings-all"]],
    },
  ];
export function declaredInvalidations(flow: string): readonly QueryKey[] {
  const rule = MUTATION_INVALIDATION_MATRIX.find((r) => r.flow === flow);
  if (!rule) {
    throw new Error(
      `flow '${flow}' is not declared in MUTATION_INVALIDATION_MATRIX ` +
        "(src/__tests__/fixtures/mutationInvalidationMatrix.ts) — declare it before testing it",
    );
  }
  return rule.invalidates;
}
export function declaredMutationCountByFile(): Map<string, number> {
  const counts = new Map<string, number>();
  for (const rule of MUTATION_INVALIDATION_MATRIX) {
    counts.set(rule.file, (counts.get(rule.file) ?? 0) + 1);
  }
  return counts;
}
