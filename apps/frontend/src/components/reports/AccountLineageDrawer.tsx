"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { Sheet } from "@/components/ui/Overlay";
import { apiOperation } from "@/lib/api";
import { formatCurrencyLocale, toDecimal, type MonetaryInput } from "@/lib/audit/money";
import { allocationClassLabel } from "@/lib/statusLabels";
import type { AccountLineageLine, AccountLineageResponse, BalanceSheetResponse } from "@/lib/types";

export interface AccountLineageTarget {
  accountId: string;
  accountName: string;
  asOfDate: string;
  startDate?: string;
  currency: string;
}

/** The row and the file that a line is from. A line that a person typed is in the journal. */
function LineSource({ source }: { source: AccountLineageLine["source"] }) {
  const link = "text-xs font-medium text-[var(--accent)] hover:underline";
  if (!source) {
    return <Link href="/journal" className={link}>Open in journal ↗</Link>;
  }
  return (
    <>
      {source.date && source.amount !== null && source.currency && (
        <p className="break-words text-xs text-muted">
          {`${source.date} · ${source.direction === "IN" ? "In" : "Out"} ${formatCurrencyLocale(source.amount, source.currency)} · ${source.text ?? ""}`}
        </p>
      )}
      <Link href={`/statements/${source.statement_id}`} className={link}>
        {source.filename ?? "Open the file"} ↗
      </Link>
    </>
  );
}

export function AccountLineageDrawer({ target, onClose }: { target: AccountLineageTarget | null; onClose: () => void }) {
  const [state, setState] = useState<{ isLoading: boolean; error: string | null; response: AccountLineageResponse | null }>({
    isLoading: false,
    error: null,
    response: null,
  });
  const targetKey = target ? `${target.accountId}:${target.asOfDate}:${target.startDate ?? ""}:${target.currency}` : null;

  useEffect(() => {
    if (!target) {
      setState({ isLoading: false, error: null, response: null });
      return;
    }
    let active = true;
    setState({ isLoading: true, error: null, response: null });
    apiOperation("account_lineage_reports_account_lineage_get", {
      query: { account_id: target.accountId, as_of_date: target.asOfDate, currency: target.currency, start_date: target.startDate },
    })
      .then((response) => {
        if (active) setState({ isLoading: false, error: null, response });
      })
      .catch((err: unknown) => {
        if (active) {
          setState({
            isLoading: false,
            error: err instanceof Error ? err.message : "Failed to load contributing transactions",
            response: null,
          });
        }
      });
    return () => {
      active = false;
    };
  }, [target, targetKey]);

  const { isLoading, error, response } = state;

  return (
    <Sheet isOpen={target !== null} onClose={onClose} title={target ? `Sources · ${target.accountName}` : "Sources"} width="max-w-lg">
      <div className="space-y-3">
        {isLoading && <p className="text-sm text-muted" role="status">Loading contributing transactions…</p>}
        {error && <div className="alert-error text-sm">{error}</div>}
        {!isLoading && !error && response && (
          response.lines.length === 0 ? (
            <p className="text-sm text-muted">No source transactions contribute to this balance yet.</p>
          ) : (
            <ul className="divide-y divide-[var(--border)]" aria-label="Contributing transactions">
              {response.lines.map((line) => (
                <li key={line.journal_line_id} className="px-1 py-3 text-sm">
                  <div className="flex items-center justify-between gap-3">
                    <span className="min-w-0">
                      <span className="block truncate font-medium">{line.memo || "Journal line"}</span>
                      <span className="block text-xs text-muted">{line.entry_date}</span>
                    </span>
                    <span className="shrink-0 font-medium tabular-nums">
                      {formatCurrencyLocale(line.amount, response.currency)}
                    </span>
                  </div>
                  <LineSource source={line.source} />
                </li>
              ))}
            </ul>
          )
        )}
      </div>
    </Sheet>
  );
}

type ExcludedHoldingRow = NonNullable<BalanceSheetResponse["excluded_holdings"]>[number];
type FormatMoney = (value: MonetaryInput, currency: string) => string;

/** One conversion gap: a missing rate, or a rate that did not convert. */
function gapText(warning: Record<string, string>): string {
  const pair = `${warning.currency} to ${warning.target_currency}`;
  return warning.type === "missing_fx_rate_excluded_holding" ? `no FX rate for ${pair}` : `FX conversion failed for ${pair}`;
}

/** A row without amounts has a valuation that did not convert: the text names each gap. */
function rowText(row: ExcludedHoldingRow, currency: string, formatMoney: FormatMoney): string {
  const label = allocationClassLabel(row.asset_class);
  if (row.net_worth === null || row.total_liabilities === null) {
    const gaps = [...new Set((row.warnings ?? []).map(gapText))].sort();
    return `${label}: amount not available (${gaps.join(", ")})`;
  }
  const liabilities = toDecimal(row.total_liabilities).isZero()
    ? ""
    : ` (net of ${formatMoney(row.total_liabilities, currency)} liabilities)`;
  return `${label} ${formatMoney(row.net_worth, currency)}${liabilities}`;
}

/**
 * Names each asset class that the restricted-holdings scope leaves out of a net worth (#2645).
 *
 * The balance sheet returns one row per excluded class. A class with excluded liabilities, for
 * example a property and its mortgage, shows its net and the liabilities. The note renders nothing
 * for the full scope.
 */
export function ExcludedHoldingsNote({
  rows,
  currency,
  formatMoney,
}: {
  rows: ExcludedHoldingRow[] | undefined;
  currency: string;
  formatMoney: FormatMoney;
}) {
  if (!rows?.length) return null;
  return (
    <div data-testid="excluded-holdings-note" className="mt-2 text-xs text-muted">
      <p>Excludes restricted and illiquid holdings:</p>
      <ul className="mt-0.5 space-y-0.5">
        {rows.map((row) => (
          <li key={row.asset_class}>{rowText(row, currency, formatMoney)}</li>
        ))}
      </ul>
    </div>
  );
}
