"use client";

import Link from "next/link";
import {
  AlertCircle,
  AlertTriangle,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Clock,
  CreditCard,
  History,
  Link2,
  RefreshCw,
  Scale,
  ShieldCheck,
  Upload,
} from "lucide-react";

import { EmptyState, LoadingState } from "@/components/ui";
import { OpenPointList, openPointsTitle } from "@/components/OpenPoints";
import { getGradeColor, getGradeLabel } from "@/hooks/useDataQualityHealth";
import { useOpenPoints } from "@/hooks/useOpenPoints";
import type {
  InvariantStatus,
  MonthContinuityBucket,
  QualityGrade,
} from "@/lib/types";

interface TrustScoreHeroProps {
  score: number;
  grade: QualityGrade;
  asOfDate: string;
  currency: string;
  isRefreshing?: boolean;
  onRefresh?: () => void;
  /**
   * Why the books are not ready yet: points are open (#2646). While it is set, the hero shows no
   * audit-ready grade: the score checks the books, not the open points.
   */
  heldReason?: string | null;
}

/** The grade label, or the hold label while an open point holds the audit-ready grade. */
export function heldGradeLabel(grade: QualityGrade, heldReason?: string | null): string {
  return heldReason && grade === "A_AUDIT_READY" ? "Points are open" : getGradeLabel(grade);
}

export function TrustScoreHero({ score, grade, asOfDate, currency, isRefreshing, onRefresh, heldReason }: TrustScoreHeroProps) {
  const held = Boolean(heldReason) && grade === "A_AUDIT_READY";
  const gradeColor = held ? "var(--warning)" : getGradeColor(grade);
  const gradeLabel = heldGradeLabel(grade, heldReason);
  const radius = 48;
  const circumference = 2 * Math.PI * radius;
  const strokeDashoffset = circumference - (score / 100) * circumference;

  return (
    <div className="card relative overflow-hidden p-6 md:p-8">
      <div className="flex flex-col items-center justify-between gap-6 md:flex-row">
        <div className="flex items-center gap-6">
          <div className="relative flex h-28 w-28 flex-shrink-0 items-center justify-center">
            <svg className="h-full w-full -rotate-90 transform" viewBox="0 0 120 120" aria-hidden="true">
              <circle cx="60" cy="60" r={radius} className="stroke-[var(--border)]" strokeWidth="10" fill="none" />
              <circle
                cx="60"
                cy="60"
                r={radius}
                stroke={gradeColor}
                strokeWidth="10"
                strokeDasharray={circumference}
                strokeDashoffset={strokeDashoffset}
                strokeLinecap="round"
                fill="none"
                className="transition-all duration-1000 ease-out"
              />
            </svg>
            <div className="absolute inset-0 flex flex-col items-center justify-center">
              <span className="text-3xl font-extrabold tracking-tight">
                {score}
                <span className="text-sm font-medium text-muted">%</span>
              </span>
            </div>
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center gap-2">
              <span
                className="inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-semibold"
                style={{ backgroundColor: `color-mix(in srgb, ${gradeColor} 15%, transparent)`, color: gradeColor }}
              >
                {score >= 80 ? <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" /> : <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />}
                {gradeLabel}
              </span>
            </div>
            <h2 className="text-xl font-bold">Data Quality & Book Health</h2>
            <p className="max-w-md text-sm text-muted">
              {held
                ? heldReason
                : score >= 95
                ? "All book checks passed: assets equal liabilities plus equity, and no month is missing."
                : score >= 80
                  ? "The books balance. Some checks below did not pass."
                  : grade === "D_OUT_OF_BALANCE"
                    ? "The books do not balance. The checks below say what differs."
                    : "Some checks did not pass. The checks below say which."}
            </p>
          </div>
        </div>

        <div className="flex flex-row items-center gap-4 text-xs text-muted md:flex-col md:items-end">
          <div>
            <span>As of: </span>
            <span className="font-medium text-[var(--foreground)]">{asOfDate}</span>
            <span className="mx-1.5">·</span>
            <span>Currency: </span>
            <span className="font-medium text-[var(--foreground)]">{currency}</span>
          </div>

          {onRefresh && (
            <button
              type="button"
              onClick={onRefresh}
              disabled={isRefreshing}
              className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border)] px-3 py-1.5 text-xs font-medium transition-colors hover:bg-[var(--background-muted)] disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`} aria-hidden="true" />
              {isRefreshing ? "Evaluating..." : "Re-evaluate"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

export function InvariantChecksGrid({
  equationInvariant,
  temporalInvariant,
  categoryInvariant,
  lineageInvariant,
}: {
  equationInvariant: InvariantStatus;
  temporalInvariant: InvariantStatus;
  categoryInvariant: InvariantStatus;
  lineageInvariant: InvariantStatus;
}) {
  const cards = [
    { invariant: equationInvariant, icon: Scale, fallbackName: "Accounting Equation Balance", proofFormula: "Assets = Liabilities + Equity (Δ = 0.00)" },
    { invariant: temporalInvariant, icon: History, fallbackName: "Statements follow each other", proofFormula: "Each statement starts where the one before it ends" },
    { invariant: categoryInvariant, icon: CreditCard, fallbackName: "Categories", proofFormula: "Every movement has a category" },
    { invariant: lineageInvariant, icon: Link2, fallbackName: "Entries lead back to a file", proofFormula: "Every entry comes from an uploaded file" },
  ];

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-base font-semibold">Book Checks & Balance Health</h3>
        <span className="text-xs text-muted">Checked on every read</span>
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        {cards.map(({ invariant, icon: Icon, fallbackName, proofFormula }) => {
          const isHealthy = Boolean(invariant?.is_healthy);
          const toneVar = isHealthy ? "var(--success)" : "var(--warning)";
          return (
            <div
              key={fallbackName}
              className={`card flex flex-col justify-between p-5 transition-colors ${
                isHealthy ? "border-[var(--border)] hover:border-[var(--success)]" : "border-[var(--warning)] bg-[color-mix(in_srgb,var(--warning)_4%,transparent)]"
              }`}
            >
              <div>
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="flex h-8 w-8 items-center justify-center rounded-lg" style={{ backgroundColor: `color-mix(in srgb, ${toneVar} 15%, transparent)`, color: toneVar }}>
                      <Icon className="h-4 w-4" aria-hidden="true" />
                    </span>
                    <span className="text-sm font-semibold">{invariant?.name || fallbackName}</span>
                  </div>
                  <span className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium" style={{ backgroundColor: `color-mix(in srgb, ${toneVar} 15%, transparent)`, color: toneVar }}>
                    {isHealthy ? <><CheckCircle2 className="h-3 w-3" aria-hidden="true" />Verified</> : <><AlertTriangle className="h-3 w-3" aria-hidden="true" />Attention</>}
                  </span>
                </div>
                <p className="mt-3 text-xs font-mono text-muted">{proofFormula}</p>
                <p className="mt-1 text-sm font-medium">{invariant?.summary || "Not checked yet."}</p>
              </div>
              {invariant?.detail && <p className="mt-3 border-t border-[var(--border)] pt-2 text-xs text-muted">{invariant.detail}</p>}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export function TemporalTimelineGrid({ timeline }: { timeline: MonthContinuityBucket[] }) {
  const buckets = timeline ?? [];

  return (
    <div className="space-y-3">
      <div className="flex flex-col justify-between gap-1 sm:flex-row sm:items-center">
        <div>
          <h3 className="text-base font-semibold">Monthly Statement Timeline</h3>
          <p className="text-xs text-muted">The last 12 months of statements</p>
        </div>
        <div className="flex items-center gap-3 text-[11px] text-muted">
          <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--success)]" /> Continuous</span>
          <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--warning)]" /> Missing Month</span>
          <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--accent)]" /> Processing</span>
          <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--border)]" /> No Data</span>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6">
        {buckets.map((bucket) => {
          const isGap = bucket.status === "GAP_DETECTED";
          const isHealthy = bucket.status === "HEALTHY";
          const isPending = bucket.status === "PENDING_PROCESSING";

          return (
            <div
              key={bucket.month}
              className={`card flex flex-col justify-between p-3.5 transition-colors ${
                isGap
                  ? "border-[var(--warning)] bg-[color-mix(in_srgb,var(--warning)_5%,transparent)]"
                  : isHealthy
                    ? "border-[var(--border)] hover:border-[var(--success)]"
                    : isPending
                      ? "border-[var(--accent)] bg-[color-mix(in_srgb,var(--accent)_5%,transparent)]"
                      : "opacity-60"
              }`}
            >
              <div>
                <div className="flex items-center justify-between">
                  <span className="font-mono text-xs font-semibold">{bucket.month}</span>
                  {isHealthy && (
                    <span title={bucket.statement_count > 0 ? "A statement covers this month" : "No movement in this month"} className="flex h-5 w-5 items-center justify-center rounded-full bg-[color-mix(in_srgb,var(--success)_15%,transparent)] text-[var(--success)]">
                      <Check className="h-3 w-3" />
                    </span>
                  )}
                  {isGap && (
                    <span title="Missing statement gap detected" className="flex h-5 w-5 items-center justify-center rounded-full bg-[color-mix(in_srgb,var(--warning)_15%,transparent)] text-[var(--warning)]">
                      <AlertCircle className="h-3 w-3" />
                    </span>
                  )}
                  {isPending && (
                    <span title="Statement currently processing" className="flex h-5 w-5 items-center justify-center rounded-full bg-[color-mix(in_srgb,var(--accent)_15%,transparent)] text-[var(--accent)]">
                      <Clock className="h-3 w-3 animate-spin" />
                    </span>
                  )}
                </div>
                <div className="mt-2 text-[11px] text-muted">
                  {bucket.statement_count > 0 ? (
                    <span>{bucket.statement_count} statement{bucket.statement_count > 1 ? "s" : ""}</span>
                  ) : isGap ? (
                    <span className="font-medium text-[var(--warning)]">Missing Period</span>
                  ) : isHealthy ? (
                    <span className="text-[var(--success)]">No movement</span>
                  ) : (
                    <span>No statements</span>
                  )}
                </div>
              </div>
              <div className="mt-3 border-t border-[var(--border)] pt-2 text-[11px]">
                {isGap ? (
                  <Link href={`/upload?month=${bucket.month}`} className="inline-flex items-center gap-1 font-medium text-[var(--warning)] hover:underline">
                    <Upload className="h-3 w-3" /> Upload
                  </Link>
                ) : isPending ? (
                  <Link href="/upload" className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline">
                    Open <ArrowUpRight className="h-3 w-3" />
                  </Link>
                ) : bucket.net_movement !== null && bucket.net_movement !== undefined ? (
                  <span className="font-mono text-muted">Net: {Number(bucket.net_movement) >= 0 ? "+" : ""}{bucket.net_movement}</span>
                ) : (
                  <span className="text-muted">—</span>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/** The list of open points (`GET /book/open`). */
export function OpenPointsSection() {
  const { data, error, isError, refetch } = useOpenPoints();

  return (
    <section id="open-points" data-testid="open-points" className="space-y-3">
      <div>
        <h2 className="text-sm font-semibold">{data?.total ? openPointsTitle(data.total) : "Open points"}</h2>
        <p className="text-xs text-muted">What no file says is booked and marked to confirm. No report waits for it.</p>
      </div>
      {!data && !isError && <LoadingState label="Loading the open points" />}
      {isError && <EmptyState role="alert" title="Couldn't load the open points" description={error.message} action={<button onClick={() => void refetch()} className="btn-secondary text-sm">Retry</button>} />}
      {data?.total === 0 && <EmptyState title="All clear" description="Nothing is open." />}
      {data && data.total > 0 && (
        <div className="card overflow-hidden">
          <OpenPointList points={data.items} />
        </div>
      )}
    </section>
  );
}
