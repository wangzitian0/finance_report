"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";

import { CashFlowPanel, PackagePanel } from "@/components/reports/CashFlowAndPackagePanels";
import { ReportDimensionBar, StatementCockpit } from "@/components/reports/ReportShell";
import { BalanceSheetPanel, IncomeStatementPanel } from "@/components/reports/StatementPanels";
import { OpenPointList } from "@/components/OpenPoints";
import { packageSentence } from "@/components/reports/package/shared";
import { Badge } from "@/components/ui";
import { personalReportPackageQuery } from "@/hooks/usePersonalReportPackage";
import { REPORT_TABS, reportsHref, useReportFilters, type ReportFilters } from "@/hooks/useReportFilters";
import { readinessVariant } from "@/lib/statusLabels";
import type { PersonalReportPackageReadinessResponse } from "@/lib/types";

/**
 * `/reports`: the three statements and the report package as tabs of one page (#2621 LC).
 *
 * `?tab=` selects the tab and Overview is the default. The old routes `/reports/balance-sheet`,
 * `/reports/income-statement`, `/reports/cash-flow` and `/reports/package` redirect here with
 * their tab. One dimension bar sets the period and the currency of every tab.
 */
export default function ReportsPage() {
  const filters = useReportFilters();
  const { tab } = filters;

  return (
    <div className="p-6">
      <div className="page-header">
        <h1 className="page-title">Reports</h1>
        <p className="page-description">Your three statements and the report package for one period. Select an amount to see its source transactions.</p>
      </div>
      <div className="mb-4">
        <ReportDimensionBar filters={filters} showScope={tab === "overview" || tab === "balance-sheet"} />
      </div>
      <nav role="tablist" aria-label="Report tabs" className="mb-6 flex gap-1 overflow-x-auto whitespace-nowrap border-b border-[var(--border)]">
        {REPORT_TABS.map((item) => (
          <Link
            key={item.id}
            href={reportsHref(item.id, filters.dimensionQuery)}
            role="tab"
            aria-selected={tab === item.id}
            className={`-mb-px shrink-0 border-b-2 px-3 py-2 text-sm font-medium transition-colors ${
              tab === item.id
                ? "border-[var(--accent)] text-[var(--foreground)]"
                : "border-transparent text-muted hover:text-[var(--foreground)]"
            }`}
          >
            {item.label}
          </Link>
        ))}
      </nav>
      <div role="tabpanel" aria-label={REPORT_TABS.find((item) => item.id === tab)?.label}>
        {tab === "overview" && <ReportsOverview filters={filters} />}
        {tab === "balance-sheet" && <BalanceSheetPanel filters={filters} />}
        {tab === "income-statement" && <IncomeStatementPanel filters={filters} />}
        {tab === "cash-flow" && <CashFlowPanel filters={filters} />}
        {tab === "package" && <PackagePanel filters={filters} />}
      </div>
    </div>
  );
}

type ReadinessLoadState = "loading" | "loaded" | "error";

function isPackageReadiness(value: unknown): value is PersonalReportPackageReadinessResponse {
  const c = value as Partial<PersonalReportPackageReadinessResponse> | null;
  return Boolean(c && typeof c.label === "string" && Array.isArray(c.blockers));
}

/** The Overview tab: whether the report package is ready and what is open, then the three statement cards. */
function ReportsOverview({ filters }: { filters: ReportFilters }) {
  // The Package tab reads the same preview key (#2583 S4): a switch to the Package tab issues no request.
  const packageQuery = useQuery({
    ...personalReportPackageQuery({ frameworkId: null, reportDate: filters.endDate, startDate: filters.startDate, currency: filters.currency }),
    // The period waits for the coverage start (#2646).
    enabled: filters.ready,
  });
  const readiness = isPackageReadiness(packageQuery.data?.readiness) ? packageQuery.data.readiness : null;
  const loadState: ReadinessLoadState = packageQuery.isError
    ? "error"
    : packageQuery.isSuccess
      ? (readiness ? "loaded" : "error")
      : "loading";

  return (
    <div className="space-y-6">
      <ReportPackageStatus readiness={readiness} loadState={loadState} packageHref={reportsHref("package", filters.dimensionQuery)} />
      <StatementCockpit filters={filters} />
    </div>
  );
}

function ReportPackageStatus({
  readiness,
  loadState,
  packageHref,
}: {
  readiness: PersonalReportPackageReadinessResponse | null;
  loadState: ReadinessLoadState;
  packageHref: string;
}) {
  const contradictions = readiness?.blockers ?? [];
  const points = readiness?.open_points ?? [];
  return (
    <section aria-label="Report package status" className="card p-5" aria-busy={loadState === "loading"}>
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="font-semibold">Report package</h2>
          <p className="mt-2 text-sm text-muted">
            {loadState === "error"
              ? "The package could not be checked. The report tabs stay available."
              : !readiness
                ? "Checking the package."
                : packageSentence(readiness.state, points.length)}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {readiness && <Badge variant={readinessVariant(readiness.state)}>{readiness.label}</Badge>}
          <Link href={packageHref} className="btn-secondary text-sm">Open report package</Link>
        </div>
      </div>
      {contradictions.map((b) => (
        <p key={b.code} className="mt-3 text-sm"><span className="font-medium">{b.label}.</span> {b.reason}</p>
      ))}
      {points.length > 0 && (
        <div className="mt-4 rounded border border-[var(--border)]">
          <OpenPointList points={points} first={10} />
        </div>
      )}
    </section>
  );
}
