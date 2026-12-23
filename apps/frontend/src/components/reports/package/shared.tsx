import Link from "next/link";
import { useState } from "react";
import { Download, FileJson, Network, Printer, Save, X } from "lucide-react";

import { ManifestEntries, PolicyDecisions, TraceabilityLineEvidence } from "@/components/reports/package/evidence";
import { SkeletonBlock } from "@/components/ui";
import { ExcludedHoldingsNote } from "@/components/reports/AccountLineageDrawer";
import { UnconfirmedCashAccounts } from "@/components/reports/UnconfirmedCashAccounts";
import { formatCurrencyLocale, subtractAmounts } from "@/lib/audit/money";
import { nodeDisplayTitle, nodeLabel, nodeSourceHref } from "@/lib/reporting/lineage";
import type {
  AnnualizedIncomeScheduleResponse,
  EvidenceLineageResponse,
  MoneyValue,
  PackageFrameworkPolicy,
  PersonalReportPackageContractResponse,
  PersonalReportPackageDocument,
  PersonalReportPackageInputCoverage,
  PersonalReportPackageNotesResponse,
  PersonalReportPackageReadinessResponse,
  PersonalReportPackageSections,
  PersonalReportPackageSnapshotSummary,
  PersonalReportPackageTraceabilityLineSummary,
  PersonalReportPackageTraceabilitySummary,
} from "@/lib/types";
import { countLabel, humanizeIdentifier } from "@/lib/statusLabels";
import { evidenceReferences } from "@/lib/types";

export const FRAMEWORK_LABELS: Record<string, string> = {
  personal_us_gaap_like: "US-like",
  personal_hkfrs_like: "HK-like",
};

export type LineagePanelState = {
  line: PersonalReportPackageTraceabilityLineSummary;
  response: EvidenceLineageResponse | null;
  isLoading: boolean;
  error: string | null;
};

export type PackageTocLink = { id: string; label: string; status?: string };

export function sectionAnchorId(sectionId: string): string {
  return `package-section-${sectionId}`;
}

export function packageTocLinks(contract: PersonalReportPackageContractResponse, includeOutputSections: boolean): PackageTocLink[] {
  const links: PackageTocLink[] = [{ id: "package-framework-selection", label: "Reporting Framework" }];
  if (includeOutputSections) {
    links.push(
      { id: "package-readiness", label: "Report Readiness" },
      { id: "package-input-manifest", label: "Authority Coverage" },
      { id: "package-framework-policy", label: "Reporting Basis" },
    );
  }
  links.push(...contract.sections.map((s) => ({ id: sectionAnchorId(s.section_id), label: s.label, status: s.status })));
  if (includeOutputSections) {
    links.push({ id: "package-traceability-detail", label: "Traceability Summary" }, { id: "package-export-contract", label: "Export Options" });
  }
  return links;
}

export function formatScheduleCurrency(value: MoneyValue, currency: string): string {
  return formatCurrencyLocale(value, currency, "en-US", { maximumFractionDigits: 0 }).replace(/\u00a0/g, " ");
}

export function renderAnchorDetail(primary: string, detailCount: number) {
  return (
    <>
      <p className="mt-1 text-xs text-muted">{primary}</p>
      {detailCount ? <p className="mt-1 font-mono text-[11px] text-muted">{countLabel(detailCount, "detail")}</p> : null}
    </>
  );
}

/** The references of the decisions and gaps that the page holds. A preview holds a first page of decisions. */
export function evidenceBundleReferences(policyResult: PackageFrameworkPolicy): string[] {
  return evidenceReferences([...(policyResult.decisions ?? []), ...(policyResult.gaps ?? [])]);
}

export function formatSnapshotTimestamp(value?: string | null): string {
  if (!value) return "Not recorded";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleString("en-US", { year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

export function snapshotDownloadLabel(snapshot: PersonalReportPackageSnapshotSummary, format: "JSON" | "CSV" | "ZIP"): string {
  const framework = FRAMEWORK_LABELS[snapshot.framework_id] ?? snapshot.framework_id;
  return `Download ${format} snapshot ${snapshot.id} for ${framework} ${snapshot.start_date} to ${snapshot.end_date}`;
}

export function PackageCover({
  contract,
  reportDate,
  startDate,
  asOfDate = reportDate,
  selectedFrameworkLabel,
}: {
  contract: PersonalReportPackageContractResponse;
  reportDate: string;
  startDate: string;
  asOfDate?: string;
  selectedFrameworkLabel: string | null;
}) {
  return (
    <section aria-label="Report package cover" className="card p-6 mb-6">
      <div className="flex flex-col gap-5 lg:flex-row lg:items-start lg:justify-between">
        <div className="min-w-0">
          <p className="text-xs uppercase tracking-wide text-muted">Personal financial-report package</p>
          <h2 className="mt-2 text-2xl font-semibold">Personal Report Package</h2>
          <p className="mt-2 break-all text-sm text-muted">{humanizeIdentifier(contract.package_id)}</p>
        </div>
        <dl className="grid gap-3 text-sm sm:grid-cols-2 lg:min-w-[28rem]">
          <div><dt className="text-xs text-muted">Framework</dt><dd className="mt-1 font-semibold">{selectedFrameworkLabel ?? "Framework not selected"}</dd></div>
          <div><dt className="text-xs text-muted">Balances as of</dt><dd className="mt-1 font-mono text-xs">{asOfDate}</dd></div>
          <div><dt className="text-xs text-muted">Report Period</dt><dd className="mt-1 font-mono text-xs">{startDate} to {reportDate}</dd></div>
          <div><dt className="text-xs text-muted">Package Version</dt><dd className="mt-1 font-mono text-xs">{contract.version}</dd></div>
        </dl>
      </div>
    </section>
  );
}

export function PackageTableOfContents({ links }: { links: PackageTocLink[] }) {
  return (
    <nav aria-label="Report package table of contents" className="card p-5 mb-6">
      <h2 className="font-semibold">Table of Contents</h2>
      <ol className="mt-4 grid gap-2 text-sm md:grid-cols-2">
        {links.map((link) => (
          <li key={link.id}>
            <a
              href={`#${link.id}`}
              aria-label={link.status ? `${link.label} ${link.status}` : link.label}
              className="flex items-center justify-between gap-3 rounded-control border border-[var(--border)] px-3 py-2 text-[var(--foreground)] transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)]"
            >
              <span>{link.label}</span>
              {link.status ? <span className="badge badge-muted">{link.status}</span> : null}
            </a>
          </li>
        ))}
      </ol>
    </nav>
  );
}

export function PackageSetupGuidance() {
  return (
    <section aria-label="Package setup guidance" className="card p-5 mb-6">
      <h2 className="font-semibold">Package Setup</h2>
      <div className="mt-4 grid gap-3 md:grid-cols-3">
        {[
          ["1", "Choose a framework", "Select US-like or HK-like before package output is loaded."],
          ["2", "Choose the period", "Set the start and end dates. Account balances are shown at the period end."],
          ["3", "Review readiness", "Package blockers appear before statements and schedules."],
        ].map(([step, title, description]) => (
          <div key={step} className="rounded border border-[var(--border)] p-3">
            <p className="font-mono text-xs text-muted">Step {step}</p>
            <p className="mt-2 font-medium">{title}</p>
            <p className="mt-1 text-sm text-muted">{description}</p>
          </div>
        ))}
      </div>
    </section>
  );
}

export function PackageLoadingSkeleton() {
  return (
    <section role="status" aria-label="Loading report package" aria-busy="true" aria-live="polite" className="space-y-4">
      <span className="sr-only">Loading package document...</span>
      <div className="grid gap-4 md:grid-cols-4">
        {Array.from({ length: 4 }).map((_, index) => (
          <div key={index} className="card p-4">
            <SkeletonBlock className="h-3 w-20" />
            <SkeletonBlock className="mt-3 h-6 w-16" />
          </div>
        ))}
      </div>
      <div className="card p-5">
        <SkeletonBlock className="h-5 w-48" />
        <div className="mt-5 grid gap-3 lg:grid-cols-2">
          {Array.from({ length: 6 }).map((_, index) => (
            <div key={index} className="rounded border border-[var(--border)] p-3">
              <SkeletonBlock className="h-4 w-3/5" />
              <SkeletonBlock className="mt-3 h-3 w-full" />
              <SkeletonBlock className="mt-2 h-3 w-4/5" />
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}

export function PackageFrameworkSelection({
  contract,
  selectedFrameworkId,
  selectedFrameworkLabel,
  reportDate,
  startDate,
  onSelectFramework,
}: {
  contract: PersonalReportPackageContractResponse;
  selectedFrameworkId: string | null;
  selectedFrameworkLabel: string | null;
  reportDate: string;
  startDate: string;
  onSelectFramework: (frameworkId: string) => void;
}) {
  const supported = contract.supported_frameworks ?? [];
  return (
    <section id="package-framework-selection" className="card p-5 mb-6">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="font-semibold">Reporting Framework</h2>
          <p className="mt-2 text-sm text-muted">
            {selectedFrameworkId ? `${selectedFrameworkLabel} selected for this package.` : "Select a framework before package output is loaded."}
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-3">
          <div className="flex flex-wrap gap-2">
            {supported.map((frameworkId) => {
              const isSelected = selectedFrameworkId === frameworkId;
              return (
                <button
                  key={frameworkId}
                  type="button"
                  className={`${isSelected ? "btn-primary" : "btn-secondary"} text-sm`}
                  aria-pressed={isSelected}
                  onClick={() => onSelectFramework(frameworkId)}
                >
                  {FRAMEWORK_LABELS[frameworkId] ?? frameworkId}
                </button>
              );
            })}
          </div>
        </div>
      </div>
      <p className="mt-3 text-sm text-muted">
        The period bar above sets the package period, for example one month with 1M. Account balances use the period end.
      </p>
      {selectedFrameworkId ? (
        <>
          <dl className="mt-5 grid gap-3 text-sm md:grid-cols-2">
            <div><dt className="text-xs text-muted">Reporting basis</dt><dd className="mt-1 font-semibold">{selectedFrameworkLabel}</dd></div>
            <div><dt className="text-xs text-muted">Report period</dt><dd className="mt-1 font-medium">{startDate} to {reportDate}</dd></div>
          </dl>
          <details className="mt-4 rounded border border-[var(--border)] p-3 text-sm print:hidden">
            <summary className="cursor-pointer font-medium">Framework setup audit details</summary>
            <dl className="mt-3 grid gap-3 md:grid-cols-2">
              <div><dt className="text-xs text-muted">Selected Framework</dt><dd className="mt-1 break-all font-mono text-xs">{selectedFrameworkId}</dd></div>
              <div><dt className="text-xs text-muted">Supported Frameworks</dt><dd className="mt-1 break-words font-mono text-xs">{supported.join(", ")}</dd></div>
            </dl>
          </details>
        </>
      ) : null}
    </section>
  );
}

export function PackageReadinessSection({ readiness }: { readiness: PersonalReportPackageReadinessResponse }) {
  const blockers = readiness.blockers ?? [];
  const inputCoverage = readiness.input_coverage ?? { manifest_decision_count: 0, authoritative_input_count: 0, unproven_input_count: 0 };
  return (
    <section id="package-readiness" className="card p-5 mb-6">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="font-semibold">Report Readiness</h2>
          <p className="mt-2 text-sm text-muted">
            {readiness.state === "blocked"
              ? `${readiness.blocking_count} blocker${readiness.blocking_count === 1 ? "" : "s"} must be resolved before package output is trusted.`
              : `Current package state is ${readiness.label.toLowerCase()}.`}
          </p>
        </div>
        <Link className="badge badge-muted" href={readiness.action_href}>{readiness.label}</Link>
      </div>
      <dl className="mt-5 grid md:grid-cols-4 gap-3 text-sm">
        <div><dt className="text-xs text-muted">Authority Decisions</dt><dd className="mt-1 font-semibold">{inputCoverage.manifest_decision_count}</dd></div>
        <div><dt className="text-xs text-muted">Authoritative Inputs</dt><dd className="mt-1 font-semibold">{inputCoverage.authoritative_input_count}</dd></div>
        <div><dt className="text-xs text-muted">Unproven Inputs</dt><dd className="mt-1 font-semibold">{inputCoverage.unproven_input_count}</dd></div>
        <div><dt className="text-xs text-muted">Blockers</dt><dd className="mt-1 font-semibold">{readiness.blocking_count}</dd></div>
      </dl>
      {blockers.length ? (
        <div className="mt-5 grid lg:grid-cols-2 gap-4">
          {blockers.map((b) => (
            <article key={b.code} className="border border-[var(--border)] rounded p-3">
              <div className="flex items-start justify-between gap-3">
                <p className="font-medium">{b.label}</p>
                <Link className="badge badge-muted" href={b.action_href}>{b.count}</Link>
              </div>
              <p className="mt-3 text-sm text-muted">{b.reason}</p>
            </article>
          ))}
        </div>
      ) : null}
      <details className="mt-5 rounded border border-[var(--border)] p-3 text-sm print:hidden">
        <summary className="cursor-pointer font-medium">Readiness audit details</summary>
        <dl className="mt-3 grid gap-3 md:grid-cols-2">
          <div><dt className="text-xs text-muted">Package state</dt><dd className="mt-1 font-mono text-xs">{readiness.state}</dd></div>
          <div><dt className="text-xs text-muted">Action href</dt><dd className="mt-1 font-mono text-xs">{readiness.action_href}</dd></div>
        </dl>
        {blockers.length ? (
          <div className="mt-4 grid gap-3 lg:grid-cols-2">
            {blockers.map((b) => (
              <article key={b.code} className="min-w-0 rounded border border-[var(--border)] p-3">
                <p className="break-all font-mono text-xs">{b.code}</p>
                <dl className="mt-2 space-y-1 text-xs">
                  <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Blocker code</dt><dd className="min-w-0 break-all font-mono text-right">{b.code}</dd></div>
                  <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Severity</dt><dd className="font-mono text-right">{b.severity}</dd></div>
                  <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Action href</dt><dd className="min-w-0 break-all font-mono text-right">{b.action_href}</dd></div>
                </dl>
              </article>
            ))}
          </div>
        ) : null}
      </details>
    </section>
  );
}

export function PackageInputManifestSection({
  coverage,
  document,
}: {
  coverage: PersonalReportPackageInputCoverage;
  document: PersonalReportPackageDocument;
}) {
  // The entries load when the user opens the audit details (#2583 S8).
  const [manifestOpen, setManifestOpen] = useState(false);
  return (
    <section id="package-input-manifest" className="card p-5 mb-6" aria-label="Authority Coverage">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="font-semibold">Authority Coverage</h2>
          <p className="mt-2 text-sm text-muted">Trust comes from the current decision graph pinned into this document, not a source label.</p>
        </div>
        <span className="badge badge-muted">{coverage.manifest_decision_count} decisions</span>
      </div>
      <dl className="mt-4 grid gap-3 text-sm md:grid-cols-2">
        <div className="rounded border border-[var(--border)] p-3"><dt className="text-xs text-muted">Authoritative inputs</dt><dd className="mt-1 font-semibold">{coverage.authoritative_input_count}</dd></div>
        <div className="rounded border border-[var(--border)] p-3"><dt className="text-xs text-muted">Unconfirmed items</dt><dd className="mt-1 font-semibold">{coverage.unproven_input_count}</dd></div>
      </dl>
      <details
        className="mt-4 rounded border border-[var(--border)] p-3 text-sm print:hidden"
        onToggle={(event) => setManifestOpen(event.currentTarget.open)}
      >
        <summary className="cursor-pointer font-medium">Authority manifest audit details</summary>
        {manifestOpen && coverage.manifest_decision_count > 0 ? <ManifestEntries document={document} /> : null}
        {manifestOpen && coverage.manifest_decision_count === 0 ? (
          <p className="mt-3 font-mono text-xs">No authority decisions are pinned for this document.</p>
        ) : null}
      </details>
    </section>
  );
}

export function PackageFrameworkPolicySection({
  policy,
  document,
}: {
  policy: PackageFrameworkPolicy;
  document: PersonalReportPackageDocument;
}) {
  // The decisions load when the user opens the audit details (#2583 S11). The cards show the first page.
  const [auditOpen, setAuditOpen] = useState(false);
  const frameworkLabel = FRAMEWORK_LABELS[policy.framework_id] ?? humanizeIdentifier(policy.framework_id);
  const gaps = policy.gaps ?? [];
  const decisions = policy.decisions ?? [];
  const requiredStatements = policy.required_statements ?? [];
  const groupedDecisions = Array.from(
    decisions
      .reduce((groups, d) => {
        const key = `${d.domain}:${d.classification}:${d.presentation}:${d.review_state}:${JSON.stringify(d.line_mappings)}`;
        const existing = groups.get(key);
        if (existing) existing.count += 1;
        else groups.set(key, { key, decision: d, count: 1 });
        return groups;
      }, new Map<string, { key: string; decision: (typeof decisions)[number]; count: number }>())
      .values(),
  );

  return (
    <section id="package-framework-policy" className="card p-5 mb-6">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="font-semibold">Reporting Basis</h2>
          <p className="mt-2 text-sm text-muted">{frameworkLabel} basis for the selected report period.</p>
        </div>
        <span className="badge badge-muted">{frameworkLabel}</span>
      </div>
      <dl className="mt-5 grid md:grid-cols-4 gap-3 text-sm">
        <div><dt className="text-xs text-muted">Reporting basis</dt><dd className="mt-1 font-semibold">{frameworkLabel}</dd></div>
        <div><dt className="text-xs text-muted">Required statements</dt><dd className="mt-1 font-semibold">{requiredStatements.length}</dd></div>
        <div><dt className="text-xs text-muted">Decisions</dt><dd className="mt-1 font-semibold">{policy.decision_count}</dd></div>
        <div><dt className="text-xs text-muted">Reporting gaps</dt><dd className="mt-1 font-semibold">{gaps.length}</dd></div>
      </dl>
      <div className="mt-5 grid lg:grid-cols-2 gap-4">
        {groupedDecisions.map(({ key, decision: d, count }) => (
          <article key={key} className="min-w-0 border border-[var(--border)] rounded p-3">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0"><p className="font-medium break-words">{humanizeIdentifier(d.domain)}</p><p className="mt-1 text-sm text-muted break-words">{d.classification}</p></div>
              <div className="flex shrink-0 flex-wrap items-center justify-end gap-1.5">
                {count > 1 ? <span className="badge badge-muted">{countLabel(count, "item")}</span> : null}
                <span className="badge badge-muted">{d.review_state === "accepted" ? "Accepted" : humanizeIdentifier(d.review_state)}</span>
              </div>
            </div>
            <p className="mt-3 text-sm text-muted break-words">{d.presentation}</p>
          </article>
        ))}
        {gaps.map((g) => (
          <article key={`${g.code}:${g.fact_id}`} className="min-w-0 border border-[var(--border)] rounded p-3">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0"><p className="font-medium break-words">{humanizeIdentifier(g.domain)}</p><p className="mt-1 text-sm text-muted break-words">{g.reason}</p></div>
              <span className="badge badge-warning shrink-0">{g.blocker ? "Blocks trusted output" : "Needs review"}</span>
            </div>
            {g.remediation ? <p className="mt-3 text-sm text-muted break-words">{g.remediation}</p> : null}
          </article>
        ))}
      </div>
      {policy.decision_count > decisions.length ? (
        <p className="mt-3 text-xs text-muted">
          {`Showing ${decisions.length} of ${policy.decision_count} decisions. The reporting basis audit details list all of them.`}
        </p>
      ) : null}
      <details
        className="mt-5 rounded border border-[var(--border)] p-3 text-sm print:hidden"
        onToggle={(event) => setAuditOpen(event.currentTarget.open)}
      >
        <summary className="cursor-pointer font-medium">Reporting basis audit details</summary>
        <dl className="mt-3 grid gap-3 md:grid-cols-2">
          <div><dt className="text-xs text-muted">Framework</dt><dd className="mt-1 break-all font-mono text-xs">{policy.framework_id}</dd></div>
          <div><dt className="text-xs text-muted">Matrix Version</dt><dd className="mt-1 font-semibold">{policy.matrix_version}</dd></div>
          <div className="md:col-span-2"><dt className="text-xs text-muted">Framework Policy Result</dt><dd className="mt-1 break-all font-mono text-xs">{policy.result_id}</dd></div>
        </dl>
        {auditOpen && policy.decision_count > 0 ? <PolicyDecisions document={document} /> : null}
        <div className="mt-4 grid gap-3 lg:grid-cols-2">
          {gaps.map((g) => (
            <article key={`audit:${g.code}:${g.fact_id}`} className="min-w-0 rounded border border-[var(--border)] p-3">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0"><p className="font-medium break-all">{g.code}</p><p className="mt-1 text-xs font-mono text-muted break-all">{g.fact_id}</p></div>
                <span className="badge badge-muted shrink-0">{g.instrument_type}</span>
              </div>
              <p className="mt-3 text-sm text-muted break-words">{g.reason}</p>
            </article>
          ))}
        </div>
      </details>
    </section>
  );
}

function PackageMetric({ label, value, currency }: { label: string; value: string | null; currency: string }) {
  return (
    <div>
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="mt-1 font-semibold">{value == null ? "Not available" : formatScheduleCurrency(value, currency)}</dd>
    </div>
  );
}

/**
 * The net worth label of a package (#2645): the document context records its scope. A document
 * frozen before #2645 records none. Its liquid figures follow the older rule (an illiquid property
 * out, its mortgage in), so neither label is true: the card shows no net worth for it.
 */
function packageNetWorthLabel(includeRestricted: boolean | null | undefined): string | null {
  if (includeRestricted === true) return "Net worth";
  if (includeRestricted === false) return "Liquid net worth";
  return null;
}

export function PackageSectionCards({
  sections,
  includeRestricted,
}: {
  sections: PersonalReportPackageSections;
  /** `context.include_restricted` of the document. Null or absent: the scope is not recorded. */
  includeRestricted?: boolean | null;
}) {
  const { balance_sheet: bs, income_statement: is, cash_flow: cf, investment_performance: inv } = sections;
  const netWorthLabel = packageNetWorthLabel(includeRestricted);
  const incompleteOpeningCoverage = cf.proof_reasons?.includes("opening_coverage_starts_after_period") ?? false;
  return (
    <div className="grid lg:grid-cols-2 gap-4 mb-6">
      <section id={sectionAnchorId("balance_sheet")} className="card p-5">
        <h2 className="font-semibold">Balance Sheet</h2>
        <dl className="mt-4 grid grid-cols-2 gap-3 text-sm">
          <PackageMetric label="Total Assets" value={bs.total_assets} currency={bs.currency} />
          <PackageMetric label="Total Liabilities" value={bs.total_liabilities} currency={bs.currency} />
          <PackageMetric label="Total Equity" value={bs.total_equity} currency={bs.currency} />
          <PackageMetric label="Net Income" value={bs.net_income} currency={bs.currency} />
          {netWorthLabel && (
            <PackageMetric
              label={netWorthLabel}
              value={subtractAmounts(bs.total_assets, bs.total_liabilities).toString()}
              currency={bs.currency}
            />
          )}
        </dl>
        {!netWorthLabel && (
          <p className="mt-3 text-xs text-muted">
            This snapshot does not record its restricted-holdings scope, so no net worth is shown.
          </p>
        )}
        <ExcludedHoldingsNote
          rows={bs.excluded_holdings}
          currency={bs.currency}
          formatMoney={(value, currency) => formatScheduleCurrency(String(value), currency)}
        />
      </section>
      <section id={sectionAnchorId("income_statement")} className="card p-5">
        <h2 className="font-semibold">Income Statement</h2>
        <dl className="mt-4 grid grid-cols-2 sm:grid-cols-3 gap-3 text-sm">
          <PackageMetric label="Income" value={is.total_income} currency={is.currency} />
          <PackageMetric label="Expenses" value={is.total_expenses} currency={is.currency} />
          <PackageMetric label="Net Income" value={is.net_income} currency={is.currency} />
        </dl>
      </section>
      <section id={sectionAnchorId("cash_flow")} className="card p-5">
        <h2 className="font-semibold">Cash Flow</h2>
        <dl className="mt-4 grid grid-cols-2 sm:grid-cols-3 gap-3 text-sm">
          <PackageMetric label="Operating" value={cf.summary.operating_activities} currency={cf.currency} />
          <PackageMetric label="Investing" value={cf.summary.investing_activities} currency={cf.currency} />
          <PackageMetric label="Financing" value={cf.summary.financing_activities} currency={cf.currency} />
          <PackageMetric label="Net Cash Flow" value={cf.summary.net_cash_flow} currency={cf.currency} />
          <PackageMetric label={incompleteOpeningCoverage ? "Known Beginning Cash" : "Beginning Cash"} value={cf.summary.beginning_cash} currency={cf.currency} />
          <PackageMetric label="Ending Cash" value={cf.summary.ending_cash} currency={cf.currency} />
          {cf.cash_bridge?.opening_stock_adjustment && (
            <PackageMetric
              label="Opening balance adjustment"
              value={cf.cash_bridge.opening_stock_adjustment}
              currency={cf.currency}
            />
          )}
        </dl>
        {cf.cash_bridge?.opening_gap_months && cf.cash_bridge.opening_gap_months.length > 0 && (
          <p className="mt-2 text-xs text-[var(--warning)]">
            Opening gap adjustment (3198). Missing month(s): {cf.cash_bridge.opening_gap_months.join(", ")}.
          </p>
        )}
        {cf.proof_reasons?.includes("opening_position_unproven") && (
          <p className="mt-3 text-sm text-[var(--warning)]">Opening balance evidence needs review. Cash flow is not yet verified.</p>
        )}
        {incompleteOpeningCoverage && (
          <p className="mt-3 text-sm text-[var(--warning)]">
            Records start after the selected period begins. Beginning cash is only the known amount; full-period cash flow is not yet verified.
          </p>
        )}
        <UnconfirmedCashAccounts names={cf.unconfirmed_cash_accounts} />
      </section>
      <section id={sectionAnchorId("investment_performance")} className="card p-5">
        <h2 className="font-semibold">Investment Performance</h2>
        <dl className="mt-4 grid grid-cols-2 sm:grid-cols-3 gap-3 text-sm">
          <PackageMetric label="Realized P&L" value={inv.realized_pnl} currency={inv.currency} />
          <PackageMetric label="Unrealized P&L" value={inv.unrealized_pnl} currency={inv.currency} />
          <PackageMetric label="Dividend Income" value={inv.dividend_income} currency={inv.currency} />
        </dl>
        <div className="mt-4 space-y-2">
          {inv.holdings.length ? inv.holdings.map((h) => (
            <div key={h.asset_identifier} className="flex justify-between gap-3 border-t border-[var(--border)] pt-2 text-sm">
              <span className="min-w-0 break-words">{h.asset_identifier}</span>
              <span className="shrink-0 font-medium">{formatScheduleCurrency(h.market_value, h.currency)}</span>
            </div>
          )) : <p className="text-sm text-muted">No investment holdings in this period.</p>}
        </div>
      </section>
    </div>
  );
}

export function PackageAnnualizedScheduleSection({ schedule }: { schedule: AnnualizedIncomeScheduleResponse }) {
  const { income, currency } = { income: schedule.income, currency: schedule.income.currency };
  return (
    <section id="package-annualized-income-detail" className="card p-5 mb-6">
      <div className="flex items-start justify-between gap-3">
        <h2 className="font-semibold">Annualized Income Schedule</h2>
        <span className="badge badge-muted shrink-0">{schedule.trailing_period_days} days</span>
      </div>
      <div className="mt-4 grid grid-cols-2 md:grid-cols-4 gap-3">
        {[
          ["Total", income.annualized_total],
          ["Salary", income.annualized_salary],
          ["Bonus", income.annualized_bonus],
          ["Dividend", income.annualized_dividend],
        ].map(([label, val]) => (
          <div key={label}><p className="text-xs text-muted">{label}</p><p className="mt-1 font-semibold">{formatScheduleCurrency(val, currency)}</p></div>
        ))}
      </div>
      <div className="mt-5 grid lg:grid-cols-2 gap-4">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold">Restricted Holdings</h3>
          <div className="mt-3 space-y-2">
            {schedule.restricted_holdings.map((h) => (
              <div key={`${h.compensation_type}:${h.ticker}`} className="border border-[var(--border)] rounded p-3">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0"><p className="font-medium break-words">{h.ticker}</p><p className="text-xs text-muted break-words">{h.compensation_type}</p></div>
                  <p className="shrink-0 font-semibold">{formatScheduleCurrency(h.fair_value, h.currency)}</p>
                </div>
                <dl className="mt-3 space-y-1 text-xs">
                  {h.vesting_schedule ? <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Vesting</dt><dd className="min-w-0 break-words text-right">{h.vesting_schedule}</dd></div> : null}
                  {h.unlock_date ? <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Unlock</dt><dd className="min-w-0 break-words text-right">{h.unlock_date}</dd></div> : null}
                </dl>
              </div>
            ))}
          </div>
        </div>
        <div className="min-w-0">
          <h3 className="text-sm font-semibold">Net Worth Treatment</h3>
          <dl className="mt-3 space-y-2 text-sm">
            <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Liquid Default</dt><dd className="min-w-0 break-all font-mono text-xs text-right">{schedule.net_worth_treatment.liquid_net_worth_default}</dd></div>
            <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Restricted Basis</dt><dd className="min-w-0 break-all font-mono text-xs text-right">{schedule.net_worth_treatment.restricted_wealth_basis}</dd></div>
          </dl>
          <ul className="mt-4 space-y-1 text-sm text-muted">
            {schedule.notes.map((n) => <li key={n}>{n}</li>)}
          </ul>
        </div>
      </div>
    </section>
  );
}

export function PackageNotesSection({ notes }: { notes: PersonalReportPackageNotesResponse }) {
  return (
    <section id="package-notes-detail" className="card p-5 mb-6">
      <div className="flex items-start justify-between gap-3">
        <h2 className="font-semibold">{notes.label}</h2>
        <span className="badge badge-muted shrink-0">{notes.status}</span>
      </div>
      <p className="mt-4 text-sm text-muted">{notes.non_compliance_statement}</p>
      <div className="mt-5 grid lg:grid-cols-2 gap-4">
        {notes.notes.map((n) => (
          <article key={n.note_id} className="min-w-0 border border-[var(--border)] rounded p-3">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0"><p className="font-medium break-words">{n.label}</p><p className="text-xs font-mono text-muted mt-1 break-all">{n.note_id}</p></div>
              <span className="badge badge-muted shrink-0">{n.owner_domain}</span>
            </div>
            <p className="mt-3 text-sm text-muted break-words">{n.disclosure}</p>
            <dl className="mt-3 space-y-1 text-xs">
              <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Basis</dt><dd className="min-w-0 break-all font-mono text-right">{n.basis}</dd></div>
              <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Source</dt><dd className="min-w-0 break-all font-mono text-right">{n.source_state}</dd></div>
            </dl>
          </article>
        ))}
      </div>
    </section>
  );
}

export function PackageExportContractSection({
  contract,
  policy,
  evidenceReferences: shownReferences,
}: {
  contract: PersonalReportPackageContractResponse;
  policy: PackageFrameworkPolicy;
  evidenceReferences: string[];
}) {
  // The page holds a first page of decisions, so it lists the references of that page. The snapshot export lists all.
  const unlisted = policy.evidence_reference_count - shownReferences.length;
  const frameworkLabel = FRAMEWORK_LABELS[policy.framework_id] ?? policy.framework_id;
  return (
    <section id="package-export-contract" className="card p-5">
      <h2 className="font-semibold">Export Options</h2>
      <p className="mt-2 text-sm text-muted">Snapshot exports are built from the selected reporting basis and evidence references.</p>
      <dl className="mt-4 space-y-2 text-sm">
        <div className="flex justify-between gap-3"><dt className="text-muted">Formats</dt><dd className="font-medium">{contract.export_contract.formats.join(", ")}</dd></div>
        <div className="flex justify-between gap-3"><dt className="text-muted">Decimal Serialization</dt><dd className="font-medium">{contract.period_semantics.decimal_serialization}</dd></div>
        <div className="flex justify-between gap-3"><dt className="text-muted">Reporting basis</dt><dd className="font-medium">{frameworkLabel}</dd></div>
      </dl>
      <details className="mt-4 rounded border border-[var(--border)] p-3 text-sm print:hidden">
        <summary className="cursor-pointer font-medium">Export audit details</summary>
        <dl className="mt-3 space-y-2">
          <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">CSV Columns</dt><dd className="min-w-0 break-words font-mono text-xs text-right">{contract.export_contract.csv_columns.join(", ")}</dd></div>
          <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Framework Policy Result</dt><dd className="min-w-0 max-w-md break-all font-mono text-xs text-right">{policy.result_id}</dd></div>
          <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Framework Policy Matrix Version</dt><dd className="font-medium">{policy.matrix_version}</dd></div>
          <div className="flex justify-between gap-3"><dt className="text-muted shrink-0">Evidence Bundle References</dt><dd className="min-w-0 max-w-md break-all font-mono text-xs text-right">{shownReferences.join(", ") || "none"}{unlisted > 0 ? ` and ${unlisted} more in the snapshot export` : ""}</dd></div>
        </dl>
      </details>
    </section>
  );
}

export function PackageSnapshotsCard({
  snapshots,
  snapshotError,
  canGenerate,
  generating,
  downloading,
  selectedSnapshotId,
  onGenerate,
  onOpen,
  onDownload,
}: {
  snapshots: PersonalReportPackageSnapshotSummary[];
  snapshotError: string | null;
  canGenerate: boolean;
  generating: boolean;
  downloading: string | null;
  selectedSnapshotId: string | null;
  onGenerate: () => void;
  onOpen: (snapshot: PersonalReportPackageSnapshotSummary) => void;
  onDownload: (snapshot: PersonalReportPackageSnapshotSummary, format: "json" | "csv" | "zip") => void;
}) {
  return (
    <section className="card p-5 mb-6 print:hidden">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="font-semibold">Saved Package Artifacts</h2>
          <p className="mt-1 text-sm text-muted">Generate an immutable package snapshot before downloading JSON, CSV, or Tax ZIP.</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" onClick={onGenerate} disabled={!canGenerate} className="btn-primary inline-flex items-center gap-2 text-sm">
            <Save className="h-4 w-4" aria-hidden="true" />
            {generating ? "Generating..." : "Generate Snapshot"}
          </button>
          <button type="button" onClick={() => window.print()} className="btn-secondary inline-flex items-center gap-2 text-sm">
            <Printer className="h-4 w-4" aria-hidden="true" />
            Print / Save as PDF
          </button>
        </div>
      </div>
      {snapshotError ? <p className="mt-3 text-sm text-[var(--error)]">{snapshotError}</p> : null}
      <div className="mt-5">
        <h3 className="text-sm font-semibold">Recent Snapshots</h3>
        {snapshots.length ? (
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-full text-left text-sm">
              <thead className="text-xs uppercase text-muted">
                <tr>
                  <th className="py-2 pr-4 font-medium">Status</th>
                  <th className="py-2 pr-4 font-medium">Framework</th>
                  <th className="py-2 pr-4 font-medium">Period</th>
                  <th className="py-2 pr-4 font-medium">Created</th>
                  <th className="py-2 font-medium">Downloads</th>
                </tr>
              </thead>
              <tbody>
                {snapshots.map((s) => (
                  <tr key={s.id} className={s.id === selectedSnapshotId ? "border-t border-[var(--border)] bg-[var(--background-muted)]" : "border-t border-[var(--border)]"}>
                    <td className="py-3 pr-4">
                      <span className="badge badge-muted">
                        {s.status === "trusted" ? "Trusted" : s.status === "legacy_unproven" ? "Legacy unproven" : "Draft"}
                      </span>
                    </td>
                    <td className="py-3 pr-4">{FRAMEWORK_LABELS[s.framework_id] ?? s.framework_id}</td>
                    <td className="py-3 pr-4 font-mono text-xs">{s.start_date} to {s.end_date}</td>
                    <td className="py-3 pr-4 text-muted">{formatSnapshotTimestamp(s.created_at)}</td>
                    <td className="py-3">
                      <div className="flex flex-wrap gap-2">
                        <button type="button" onClick={() => onOpen(s)} disabled={s.status === "legacy_unproven"} className="btn-secondary text-xs">
                          {s.id === selectedSnapshotId ? "Open" : "Reopen"}
                        </button>
                        <button
                          type="button"
                          onClick={() => onDownload(s, "json")}
                          disabled={downloading === `${s.id}:json`}
                          className="btn-secondary inline-flex items-center gap-2 text-xs"
                          aria-label={snapshotDownloadLabel(s, "JSON")}
                        >
                          <FileJson className="h-4 w-4" aria-hidden="true" />JSON
                        </button>
                        <button
                          type="button"
                          onClick={() => onDownload(s, "csv")}
                          disabled={downloading === `${s.id}:csv`}
                          className="btn-secondary inline-flex items-center gap-2 text-xs"
                          aria-label={snapshotDownloadLabel(s, "CSV")}
                        >
                          <Download className="h-4 w-4" aria-hidden="true" />CSV
                        </button>
                        <button
                          type="button"
                          onClick={() => onDownload(s, "zip")}
                          disabled={downloading === `${s.id}:zip`}
                          className="btn-secondary inline-flex items-center gap-2 text-xs"
                          aria-label={snapshotDownloadLabel(s, "ZIP")}
                        >
                          <Download className="h-4 w-4" aria-hidden="true" />Tax ZIP
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="mt-3 text-sm text-muted">No saved package snapshots yet.</p>
        )}
      </div>
    </section>
  );
}

function TraceabilityLineCard({
  line,
  document,
  onTrace,
}: {
  line: PersonalReportPackageTraceabilityLineSummary;
  document: PersonalReportPackageDocument;
  onTrace: (line: PersonalReportPackageTraceabilityLineSummary) => void;
}) {
  // The details of the line load when the user opens it (#2583 S8).
  const [open, setOpen] = useState(false);
  const evidenceId = `package-line-evidence-${line.line_id.replace(/[^a-z0-9_-]/gi, "-")}`;
  return (
    <article className="rounded border border-[var(--border)] p-3">
      <div className="flex items-start justify-between gap-3">
        <div><p className="font-medium">{line.label}</p><p className="mt-1 text-xs text-muted">{humanizeIdentifier(line.section_id)}</p></div>
        <button
          type="button"
          className="btn-secondary inline-flex h-9 w-9 items-center justify-center p-0"
          aria-label={`Trace evidence for ${line.label}`}
          title="Trace evidence"
          onClick={() => onTrace(line)}
        >
          <Network aria-hidden="true" className="h-4 w-4" />
        </button>
      </div>
      <div className="mt-3 flex flex-wrap gap-2 text-xs">
        <span className="badge badge-muted">Source {humanizeIdentifier(line.source_anchor.state).toLowerCase()}</span>
        <span className="badge badge-muted">Ledger {humanizeIdentifier(line.ledger_anchor.state).toLowerCase()}</span>
        <span className="badge badge-muted">{countLabel(line.anchor_count ?? 0, "evidence anchor")}</span>
      </div>
      <button
        type="button"
        className="btn-secondary mt-3 text-xs"
        aria-expanded={open}
        aria-controls={evidenceId}
        aria-label={`${open ? "Hide" : "Show"} evidence details for ${line.label}`}
        onClick={() => setOpen((value) => !value)}
      >
        {open ? "Hide evidence details" : "Show evidence details"}
      </button>
      {open ? (
        <div id={evidenceId}>
          <TraceabilityLineEvidence document={document} line={line} />
        </div>
      ) : null}
    </article>
  );
}

export function PackageTraceabilitySection({
  appendix,
  document,
  onTrace,
}: {
  appendix: PersonalReportPackageTraceabilitySummary;
  document: PersonalReportPackageDocument;
  onTrace: (line: PersonalReportPackageTraceabilityLineSummary) => void;
}) {
  const linesWithEvidence = appendix.lines.filter((l) => l.source_anchor.state === "available" || l.ledger_anchor.state === "available").length;
  return (
    <section id="package-traceability-detail" className="card p-5 mb-6">
      <div className="flex items-start justify-between gap-3">
        <h2 className="font-semibold">Traceability Summary</h2>
        <span className="badge badge-muted">{humanizeIdentifier(appendix.status)}</span>
      </div>
      <dl className="mt-5 grid gap-3 text-sm md:grid-cols-3">
        <div><dt className="text-xs text-muted">Report lines with evidence</dt><dd className="mt-1 font-semibold">{linesWithEvidence}</dd></div>
        <div><dt className="text-xs text-muted">Completeness warnings</dt><dd className="mt-1 font-semibold">{appendix.completeness_warnings.length}</dd></div>
        <div><dt className="text-xs text-muted">Appendix status</dt><dd className="mt-1 font-semibold">{humanizeIdentifier(appendix.status)}</dd></div>
      </dl>
      <div className="mt-5 grid items-start gap-4 lg:grid-cols-2">
        {appendix.lines.map((line) => (
          <TraceabilityLineCard key={line.line_id} line={line} document={document} onTrace={onTrace} />
        ))}
      </div>
      <div className="mt-5 grid lg:grid-cols-2 gap-4">
        {appendix.completeness_warnings.map((w) => (
          <article key={w.code} className="border border-[var(--border)] rounded p-3">
            <div className="flex items-start justify-between gap-3">
              <p className="font-medium">{w.label}</p>
              <span className="badge badge-muted">{humanizeIdentifier(w.state)}</span>
            </div>
            {w.remediation ? <p className="mt-3 text-sm text-muted">{w.remediation}</p> : null}
          </article>
        ))}
      </div>
      <details className="mt-5 rounded border border-[var(--border)] p-3 text-sm print:hidden">
        <summary className="cursor-pointer font-medium">Traceability audit details</summary>
        <p className="mt-3 text-xs text-muted">{appendix.label}</p>
        <div className="mt-3 overflow-x-auto">
          <table className="min-w-full text-sm">
            <thead className="text-left text-xs text-muted">
              <tr>
                <th className="py-2 pr-4 font-medium">Line</th>
                <th className="py-2 pr-4 font-medium">Source</th>
                <th className="py-2 pr-4 font-medium">Ledger</th>
                <th className="py-2 font-medium">Coverage</th>
              </tr>
            </thead>
            <tbody>
              {appendix.lines.map((line) => (
                <tr key={line.line_id} className="border-t border-[var(--border)] align-top">
                  <td className="py-3 pr-4"><p className="font-mono text-xs">{line.line_id}</p><p className="mt-1 text-xs text-muted">{line.label}</p></td>
                  <td className="py-3 pr-4">
                    <p className="font-mono text-xs">{line.source_state}</p>
                    {renderAnchorDetail((line.source_anchor.source_types ?? []).join(", ") || line.source_anchor.state, line.source_anchor.detail_count)}
                  </td>
                  <td className="py-3 pr-4">
                    <p className="font-mono text-xs">{line.ledger_anchor.state}</p>
                    {renderAnchorDetail((line.ledger_anchor.entry_statuses ?? []).join(", ") || line.ledger_anchor.unavailable_reason || line.ledger_anchor.state, line.ledger_anchor.detail_count)}
                  </td>
                  <td className="py-3">
                    <div className="flex flex-col gap-2">
                      <span className="font-mono text-xs text-muted">{line.anchor_count ?? 0} anchors</span>
                      {line.blocker_codes?.length ? <span className="font-mono text-xs text-muted">{line.blocker_codes.join(", ")}</span> : null}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="mt-4 grid gap-3 lg:grid-cols-2">
          {appendix.completeness_warnings.map((w) => (
            <article key={`audit:${w.code}`} className="rounded border border-[var(--border)] p-3">
              <p className="font-medium">{w.label}</p>
              <dl className="mt-2 space-y-1 text-xs">
                <div className="flex justify-between gap-3"><dt className="text-muted">Code</dt><dd className="font-mono text-right">{w.code}</dd></div>
                <div className="flex justify-between gap-3"><dt className="text-muted">State</dt><dd className="font-mono text-right">{w.state}</dd></div>
              </dl>
            </article>
          ))}
        </div>
      </details>
    </section>
  );
}

export function LineagePanelModal({ panel, onClose }: { panel: LineagePanelState; onClose: () => void }) {
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-end bg-black/30 p-4">
      <section role="dialog" aria-modal="true" aria-label="Evidence Lineage" className="flex max-h-[calc(100vh-2rem)] w-full max-w-3xl flex-col overflow-hidden rounded border border-[var(--border)] bg-[var(--background)] shadow-xl">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] p-4">
          <div><p className="text-xs font-mono text-muted">{panel.line.line_id}</p><h2 className="mt-1 font-semibold">Evidence Lineage</h2></div>
          <button type="button" className="btn-secondary inline-flex h-9 w-9 items-center justify-center p-0" aria-label="Close evidence lineage" onClick={onClose}>
            <X aria-hidden="true" className="h-4 w-4" />
          </button>
        </div>
        <div className="overflow-y-auto p-4">
          {panel.isLoading ? (
            <p className="text-sm text-muted">Loading evidence lineage...</p>
          ) : panel.error ? (
            <p className="text-sm text-[var(--error)]">{panel.error}</p>
          ) : panel.response ? (
            <div className="space-y-5">
              {panel.response.blockers.length ? (
                <div className="space-y-2">
                  {panel.response.blockers.map((b) => (
                    <div key={b.code} className="rounded border border-[var(--border)] p-3">
                      <p className="font-mono text-xs">{b.code}</p><p className="mt-1 text-sm text-muted">{b.message}</p>
                    </div>
                  ))}
                </div>
              ) : null}
              <div>
                <h3 className="text-sm font-semibold">Nodes</h3>
                <div className="mt-3 grid gap-3 md:grid-cols-2">
                  {panel.response.nodes.map((node) => {
                    const displayTitle = nodeDisplayTitle(node);
                    const sourceHref = nodeSourceHref(node);
                    return (
                      <article key={node.id} className="rounded border border-[var(--border)] p-3">
                        <div className="flex items-start justify-between gap-3">
                          <p className="font-mono text-xs">{node.node_kind}</p>
                          <span className="badge badge-muted">{node.entity_type}</span>
                        </div>
                        {sourceHref && (
                          <div className="mt-1.5">
                            <Link href={sourceHref} className="inline-flex items-center gap-1 text-xs font-medium text-[var(--accent)] hover:underline">
                              {displayTitle ? `${displayTitle} ↗` : "Open source ↗"}
                            </Link>
                          </div>
                        )}
                        <p className="mt-2 break-words font-mono text-[11px] text-muted">{nodeLabel(node)}</p>
                      </article>
                    );
                  })}
                </div>
              </div>
              <div>
                <h3 className="text-sm font-semibold">Edges</h3>
                <div className="mt-3 space-y-2">
                  {panel.response.edges.map((edge) => (
                    <article key={edge.id} className="rounded border border-[var(--border)] p-3">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-xs">{edge.relation}</span>
                        <span className="badge badge-muted">{edge.direction}</span>
                        <span className="font-mono text-xs text-muted">depth {edge.depth}</span>
                      </div>
                    </article>
                  ))}
                </div>
              </div>
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}
