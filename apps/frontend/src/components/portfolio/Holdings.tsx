"use client";

import Link from "next/link";
import { PortfolioHolding } from "@/lib/types";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { formatQuantity } from "@/lib/audit/quantity";
import { formatDateDisplay } from "@/lib/date";
import { formatSignedPercentFromPercentValue } from "@/lib/audit/ratio/format";
import { pnlColorClass } from "@/lib/statusLabels";
import { portfolioHoldingHref } from "@/components/navigation";
import { ProvenanceBadge } from "@/components/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { apiOperation } from "@/lib/api";
import { NO_PURCHASE_RECORDED } from "@/lib/portfolio/portfolioPerformance";

const VERIFICATION_BADGES: Record<string, { label: string; cls: string }> = {
  VERIFIED_DUAL_TABLE: { label: "Verified Dual-Table", cls: "badge-success" },
  SNAPSHOT_ONLY: { label: "Snapshot Only", cls: "badge-muted" },
  LOT_ONLY: { label: "Trade Lots", cls: "badge-primary" },
  QUANTITY_DRIFT: { label: "Quantity Drift", cls: "badge-warning" },
};

function VerificationStateBadge({ state }: { state?: string | null }) {
  const meta = state ? VERIFICATION_BADGES[state] : undefined;
  if (!meta) return null;
  return (
    <span className={`badge ${meta.cls}`} data-testid={`verification-badge-${state}`}>
      {meta.label}
    </span>
  );
}

/** A cost or a profit is null when no purchase is recorded for the position (#2920). */
function optionalCurrency(value: string | null | undefined, currency: string): string {
  return value == null ? "—" : formatCurrencyLocale(value, currency);
}

function optionalPercent(value: string | null | undefined): string {
  return value == null ? "—" : formatSignedPercentFromPercentValue(value);
}

function optionalPnlClass(value: string | null | undefined): string {
  return value == null ? "text-muted" : pnlColorClass(value);
}

interface HoldingsTableProps {
  holdings: PortfolioHolding[];
  showDisposed?: boolean;
}

export function HoldingsTable({
  holdings,
  showDisposed = false,
}: HoldingsTableProps) {
  const filtered = showDisposed
    ? holdings
    : holdings.filter((h) => h.status === "active");

  if (filtered.length === 0) {
    return (
      <div className="card p-8 text-center">
        <div className="inline-flex items-center justify-center w-12 h-12 rounded-full bg-[var(--background-muted)] text-muted mb-4">
          <svg
            className="w-6 h-6"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M20 7l-8-4-8 4m16 0l-8 4m8-4v10l-8 4m0-10L4 7m8 4v10M4 7v10l8 4"
            />
          </svg>
        </div>
        <p className="text-muted">No holdings found</p>
        <p className="text-sm text-muted mt-1">
          Upload brokerage statements and reconcile to see holdings.
        </p>
      </div>
    );
  }

  // Group by broker/account
  const grouped = filtered.reduce(
    (groups, h) => {
      const key = h.account_name ?? "Unknown";
      if (!groups[key]) groups[key] = [];
      groups[key].push(h);
      return groups;
    },
    {} as Record<string, PortfolioHolding[]>,
  );

  return (
    <div className="space-y-4 min-w-0">
      {Object.entries(grouped).map(([broker, brokerHoldings]) => (
        <div key={broker} className="card overflow-hidden min-w-0">
          <div className="card-header flex items-center justify-between gap-2 min-w-0">
            <div className="flex items-center gap-2 min-w-0">
              <span className="badge badge-primary truncate">{broker}</span>
              <span className="text-xs text-muted whitespace-nowrap shrink-0">
                {brokerHoldings.length} holdings
              </span>
            </div>
          </div>
          <div className="overflow-x-auto max-w-full">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-[var(--border)]">
                  <th className="text-left px-3 sm:px-4 py-2 font-medium">Asset</th>
                  <th className="hidden sm:table-cell text-right px-4 py-2 font-medium">Qty</th>
                  <th className="hidden md:table-cell text-right px-4 py-2 font-medium">
                    Cost Basis
                  </th>
                  <th className="text-right px-3 sm:px-4 py-2 font-medium">
                    Market Value
                  </th>
                  <th className="text-right px-3 sm:px-4 py-2 font-medium">P&L</th>
                  <th className="hidden md:table-cell text-right px-4 py-2 font-medium">P&L %</th>
                  <th className="hidden lg:table-cell text-left px-4 py-2 font-medium">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {brokerHoldings.map((h) => (
                  <tr
                    key={h.id}
                    className="hover:bg-[var(--background-muted)]/50 transition-colors"
                  >
                    <td className="px-3 sm:px-4 py-2 min-w-0">
                      <span className="inline-flex flex-wrap items-center gap-1.5">
                        <Link
                          href={portfolioHoldingHref(h.asset_identifier)}
                          className="font-medium font-mono text-[var(--accent)] hover:underline"
                        >
                          {h.asset_identifier}
                        </Link>
                        <ProvenanceBadge provenance={h.provenance} />
                        <VerificationStateBadge state={h.verification_state} />
                      </span>
                      <div className="text-xs text-muted mt-0.5">
                        {formatDateDisplay(h.acquisition_date)}
                        {h.sector && ` · ${h.sector}`}
                        {/* #1487: a foreign holding's values below are shown in
                            the reporting currency — surface its native currency
                            so the denomination is never hidden. */}
                        {h.native_currency && h.native_currency !== h.currency && (
                          <span title={`Denominated in ${h.native_currency}; values shown in ${h.currency}`}>
                            {` · ${h.native_currency}-denominated`}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="hidden sm:table-cell px-4 py-2 text-right font-mono whitespace-nowrap">
                      {formatQuantity(h.quantity)}
                    </td>
                    <td className="hidden md:table-cell px-4 py-2 text-right whitespace-nowrap tabular-nums">
                      {h.cost_basis == null ? (
                        <span className="text-muted" title="Cost and profit need a recorded purchase">
                          {NO_PURCHASE_RECORDED}
                        </span>
                      ) : (
                        formatCurrencyLocale(h.cost_basis, h.currency)
                      )}
                    </td>
                    <td className="px-3 sm:px-4 py-2 text-right font-medium whitespace-nowrap tabular-nums">
                      {formatCurrencyLocale(h.market_value, h.currency)}
                    </td>
                    <td
                      className={`px-3 sm:px-4 py-2 text-right font-medium whitespace-nowrap tabular-nums ${optionalPnlClass(h.unrealized_pnl)}`}
                      title={h.unrealized_pnl == null ? NO_PURCHASE_RECORDED : undefined}
                    >
                      {optionalCurrency(h.unrealized_pnl, h.currency)}
                    </td>
                    <td
                      className={`hidden md:table-cell px-4 py-2 text-right whitespace-nowrap tabular-nums ${optionalPnlClass(h.unrealized_pnl_percent)}`}
                    >
                      {optionalPercent(h.unrealized_pnl_percent)}
                    </td>
                    <td className="hidden lg:table-cell px-4 py-2 whitespace-nowrap">
                      <span
                        className={`badge ${h.status === "active" ? "badge-success" : "badge-muted"}`}
                      >
                        {h.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </div>
  );
}

// The body of the holding drawer that `/portfolio?ticker=` opens.
export function HoldingDetail({ ticker }: { ticker: string }) {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<"overview" | "dividends" | "realized">("overview");
  const [savingMethod, setSavingMethod] = useState(false);
  const [divPayDate, setDivPayDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [divAmount, setDivAmount] = useState("");
  const [divWithholdingTax, setDivWithholdingTax] = useState("0.00");
  const [divCurrency, setDivCurrency] = useState("");
  const [divError, setDivError] = useState<string | null>(null);

  const { data: allHoldings, isLoading, error, refetch } = useQuery({
    queryKey: ["portfolio-holdings-all"],
    queryFn: () => apiOperation("get_holdings_portfolio_holdings_get", { query: { include_disposed: true } }).then((r) => r.items),
  });
  const { data: dividends = [], refetch: refetchDividends } = useQuery({
    queryKey: ["portfolio-dividends", ticker],
    queryFn: () => apiOperation("get_holding_dividends_portfolio__ticker__dividends_get", { path: { ticker } }),
  });
  const { data: realizedLots = [], refetch: refetchRealized } = useQuery({
    queryKey: ["portfolio-realized", ticker],
    queryFn: () => apiOperation("get_holding_realized_lots_portfolio__ticker__realized_get", { path: { ticker } }),
  });

  const recordDividendMutation = useMutation({
    mutationFn: (body: { payment_date: string; amount: string; withholding_tax: string; currency: string }) =>
      apiOperation("create_holding_dividend_portfolio__ticker__dividends_post", {
        path: { ticker },
        body: {
          payment_date: body.payment_date,
          amount: body.amount,
          withholding_tax: body.withholding_tax,
          currency: body.currency,
          dividend_type: "ordinary",
        },
      }),
    onSuccess: async () => {
      setDivAmount("");
      setDivWithholdingTax("0.00");
      setDivError(null);
      await queryClient.invalidateQueries({ queryKey: ["portfolio-dividends"] });
      await queryClient.invalidateQueries({ queryKey: ["portfolio-holdings-all"] });
      await refetchDividends();
    },
    onError: (err: Error) => setDivError(err.message),
  });

  const holdings = allHoldings?.filter((h) => h.asset_identifier === ticker) ?? [];
  const activeHoldings = holdings.filter((h) => h.status === "active");
  const disposedHoldings = holdings.filter((h) => h.status === "disposed");

  if (isLoading) {
    return (
      <div className="card p-8 text-center text-muted">
        <div className="inline-block w-5 h-5 border-2 border-current border-t-transparent rounded-full animate-spin mb-2" />
        <p className="text-sm">Loading holding details...</p>
      </div>
    );
  }

  if (error) {
    return (
      <div className="card p-8 text-center" role="alert" aria-live="polite">
        <p className="text-[var(--foreground)] font-medium mb-2">Failed to load holding</p>
        <p className="text-sm text-muted mb-6">{error instanceof Error ? error.message : "Unknown error"}</p>
        <button onClick={() => refetch()} className="btn-secondary">Retry</button>
      </div>
    );
  }

  if (holdings.length === 0) {
    return (
      <div className="card p-8 text-center">
        <p className="text-muted">No holdings found for <span className="font-mono font-medium">{ticker}</span></p>
      </div>
    );
  }

  const primary = activeHoldings[0] ?? holdings[0];
  const selectedCostBasisMethod = primary.cost_basis_method ?? "FIFO";

  const updateCostBasisMethod = async (method: "FIFO" | "LIFO" | "AvgCost") => {
    setSavingMethod(true);
    try {
      await apiOperation("update_holding_cost_basis_method_portfolio__ticker__patch", {
        path: { ticker },
        body: { cost_basis_method: method },
      });
      await Promise.all([refetch(), refetchRealized(), refetchDividends()]);
    } finally {
      setSavingMethod(false);
    }
  };

  return (
    <div>
      <div className="mb-4 flex flex-wrap items-center gap-2 text-sm text-muted">
        <span>
          {primary.sector && `${primary.sector} · `}
          {primary.geography && `${primary.geography} · `}
          {primary.asset_type ?? "Equity"}
        </span>
        <VerificationStateBadge state={primary.verification_state} />
      </div>

      <div className="mb-6 flex flex-col gap-3 border-b border-[var(--border)] pb-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex gap-2" role="tablist" aria-label="Holding detail views">
          {([["overview", "Overview"], ["dividends", "Dividends"], ["realized", "Realized P&L"]] as const).map(([value, label]) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={activeTab === value}
              onClick={() => setActiveTab(value)}
              className={`inline-flex min-h-[44px] items-center rounded border px-3 py-2.5 text-sm ${activeTab === value ? "border-[var(--accent)] text-[var(--accent)]" : "border-[var(--border)] text-muted"}`}
            >
              {label}
            </button>
          ))}
        </div>
        <label className="flex items-center gap-2 text-sm text-muted">
          <span>Cost basis method</span>
          <select
            value={selectedCostBasisMethod}
            disabled={savingMethod}
            onChange={(e) => updateCostBasisMethod(e.target.value as "FIFO" | "LIFO" | "AvgCost")}
            className="rounded border border-[var(--border)] bg-[var(--background)] px-2 py-1 text-sm text-[var(--foreground)]"
          >
            <option value="FIFO">FIFO</option>
            <option value="LIFO">LIFO</option>
            <option value="AvgCost">AvgCost</option>
          </select>
        </label>
      </div>

      {activeTab === "overview" && (
        <>
          <div className="grid gap-4 sm:grid-cols-2 mb-6">
            <div className="card p-5">
              <p className="text-xs text-muted uppercase tracking-wide">Market Value</p>
              <p className="text-2xl font-semibold mt-1">{formatCurrencyLocale(primary.market_value, primary.currency)}</p>
            </div>
            <div className="card p-5">
              <p className="text-xs text-muted uppercase tracking-wide">Cost Basis</p>
              <p className="text-2xl font-semibold mt-1">{optionalCurrency(primary.cost_basis, primary.currency)}</p>
              {primary.cost_basis == null && (
                <p className="text-xs text-muted mt-0.5">{NO_PURCHASE_RECORDED}</p>
              )}
            </div>
            <div className="card p-5">
              <p className="text-xs text-muted uppercase tracking-wide">Unrealized P&L</p>
              <p className={`text-2xl font-semibold mt-1 ${optionalPnlClass(primary.unrealized_pnl)}`}>
                {optionalCurrency(primary.unrealized_pnl, primary.currency)}
              </p>
              <p className={`text-sm mt-0.5 ${optionalPnlClass(primary.unrealized_pnl_percent)}`}>
                {optionalPercent(primary.unrealized_pnl_percent)}
              </p>
            </div>
            <div className="card p-5">
              <p className="text-xs text-muted uppercase tracking-wide">Quantity</p>
              <p className="text-2xl font-semibold mt-1 font-mono">{formatQuantity(primary.quantity)}</p>
              <p className="text-xs text-muted mt-0.5">{primary.cost_basis_method ?? "Default"} method</p>
            </div>
          </div>

          {activeHoldings.length > 0 && (
            <div className="card mb-6 overflow-hidden min-w-0">
              <div className="card-header"><h2 className="text-sm font-medium">Active Lots</h2></div>
              <div className="overflow-x-auto max-w-full">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-[var(--border)]">
                      <th className="text-left px-4 py-2 font-medium">Account</th>
                      <th className="text-right px-4 py-2 font-medium">Qty</th>
                      <th className="text-right px-4 py-2 font-medium">Cost Basis</th>
                      <th className="text-right px-4 py-2 font-medium">Market Value</th>
                      <th className="text-right px-4 py-2 font-medium">P&L</th>
                      <th className="text-left px-4 py-2 font-medium">Acquired</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {activeHoldings.map((h) => (
                      <tr key={h.id} className="hover:bg-[var(--background-muted)]/50">
                        <td className="px-4 py-2">{h.account_name ?? "Unknown"}</td>
                        <td className="px-4 py-2 text-right font-mono">{formatQuantity(h.quantity)}</td>
                        <td className="px-4 py-2 text-right">{optionalCurrency(h.cost_basis, h.currency)}</td>
                        <td className="px-4 py-2 text-right font-medium">{formatCurrencyLocale(h.market_value, h.currency)}</td>
                        <td className={`px-4 py-2 text-right font-medium ${optionalPnlClass(h.unrealized_pnl)}`}>
                          {optionalCurrency(h.unrealized_pnl, h.currency)}
                        </td>
                        <td className="px-4 py-2">{formatDateDisplay(h.acquisition_date)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {disposedHoldings.length > 0 && (
            <div className="card overflow-hidden min-w-0">
              <div className="card-header"><h2 className="text-sm font-medium">Disposed Lots</h2></div>
              <div className="overflow-x-auto max-w-full">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-[var(--border)]">
                      <th className="text-left px-4 py-2 font-medium">Account</th>
                      <th className="text-right px-4 py-2 font-medium">Qty</th>
                      <th className="text-right px-4 py-2 font-medium">Cost Basis</th>
                      <th className="text-left px-4 py-2 font-medium">Acquired</th>
                      <th className="text-left px-4 py-2 font-medium">Disposed</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {disposedHoldings.map((h) => (
                      <tr key={h.id} className="hover:bg-[var(--background-muted)]/50 text-muted">
                        <td className="px-4 py-2">{h.account_name ?? "Unknown"}</td>
                        <td className="px-4 py-2 text-right font-mono">{formatQuantity(h.quantity)}</td>
                        <td className="px-4 py-2 text-right">{optionalCurrency(h.cost_basis, h.currency)}</td>
                        <td className="px-4 py-2">{formatDateDisplay(h.acquisition_date)}</td>
                        <td className="px-4 py-2">{h.disposal_date ? formatDateDisplay(h.disposal_date) : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}

      {activeTab === "dividends" && (
        <div className="space-y-4">
          <form
            className="card p-4 space-y-3"
            data-testid="record-dividend-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (!divAmount.trim()) {
                setDivError("Enter a gross dividend amount");
                return;
              }
              recordDividendMutation.mutate({
                payment_date: divPayDate,
                amount: divAmount.trim(),
                withholding_tax: divWithholdingTax.trim() || "0.00",
                currency: (divCurrency.trim() || primary.currency || "USD").toUpperCase(),
              });
            }}
          >
            <h2 className="text-sm font-medium">Record Dividend</h2>
            <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
              <label className="grid gap-1 text-xs font-medium text-muted">
                <span>Payment date</span>
                <input
                  type="date"
                  className="input"
                  data-testid="dividend-payment-date"
                  value={divPayDate}
                  onChange={(e) => setDivPayDate(e.target.value)}
                />
              </label>
              <label className="grid gap-1 text-xs font-medium text-muted">
                <span>Gross dividend</span>
                <input
                  className="input"
                  inputMode="decimal"
                  data-testid="dividend-gross-amount"
                  value={divAmount}
                  onChange={(e) => setDivAmount(e.target.value)}
                  placeholder="100.00"
                />
              </label>
              <label className="grid gap-1 text-xs font-medium text-muted">
                <span>Withholding tax</span>
                <input
                  className="input"
                  inputMode="decimal"
                  data-testid="dividend-withholding-tax"
                  value={divWithholdingTax}
                  onChange={(e) => setDivWithholdingTax(e.target.value)}
                  placeholder="15.00"
                />
              </label>
              <label className="grid gap-1 text-xs font-medium text-muted">
                <span>Dividend currency</span>
                <input
                  className="input uppercase"
                  data-testid="dividend-currency"
                  value={divCurrency || primary.currency}
                  onChange={(e) => setDivCurrency(e.target.value)}
                  maxLength={3}
                />
              </label>
            </div>
            {divError && <p className="text-xs text-[var(--danger)]" role="alert">{divError}</p>}
            <div className="flex justify-end">
              <button
                type="submit"
                disabled={recordDividendMutation.isPending}
                className="btn-primary text-xs px-3 py-1.5"
                data-testid="submit-dividend"
              >
                {recordDividendMutation.isPending ? "Recording..." : "Record Dividend"}
              </button>
            </div>
          </form>

          <div className="card overflow-hidden min-w-0">
          <div className="card-header"><h2 className="text-sm font-medium">Dividend Events</h2></div>
          <div className="overflow-x-auto max-w-full">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-[var(--border)]">
                  <th className="text-left px-4 py-2 font-medium">Ex Date</th>
                  <th className="text-left px-4 py-2 font-medium">Pay Date</th>
                  <th className="text-right px-4 py-2 font-medium">Amount</th>
                  <th className="text-left px-4 py-2 font-medium">Currency</th>
                  <th className="text-left px-4 py-2 font-medium">Reinvested</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {dividends.length ? (
                  dividends.map((event) => (
                    <tr key={event.id}>
                      <td className="px-4 py-2">{formatDateDisplay(event.ex_date)}</td>
                      <td className="px-4 py-2">{formatDateDisplay(event.pay_date)}</td>
                      <td className="px-4 py-2 text-right">{formatCurrencyLocale(event.amount, event.currency)}</td>
                      <td className="px-4 py-2">{event.currency}</td>
                      <td className="px-4 py-2">{event.reinvested ? "Yes" : "No"}</td>
                    </tr>
                  ))
                ) : (
                  <tr><td className="px-4 py-6 text-center text-muted" colSpan={5}>No dividends recorded.</td></tr>
                )}
              </tbody>
            </table>
          </div>
          </div>
        </div>
      )}

      {activeTab === "realized" && (
        <div className="card overflow-hidden min-w-0">
          <div className="card-header"><h2 className="text-sm font-medium">Realized P&L Lots</h2></div>
          <div className="overflow-x-auto max-w-full">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-[var(--border)]">
                  <th className="text-left px-4 py-2 font-medium">Lot</th>
                  <th className="text-left px-4 py-2 font-medium">Acquired</th>
                  <th className="text-left px-4 py-2 font-medium">Sold</th>
                  <th className="text-right px-4 py-2 font-medium">Quantity</th>
                  <th className="text-right px-4 py-2 font-medium">Basis</th>
                  <th className="text-right px-4 py-2 font-medium">Proceeds</th>
                  <th className="text-right px-4 py-2 font-medium">Gain/Loss</th>
                  <th className="text-right px-4 py-2 font-medium">Holding Period</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {realizedLots.length ? (
                  realizedLots.map((lot) => (
                    <tr key={lot.lot_id}>
                      <td className="px-4 py-2 font-mono">{lot.lot_id.slice(0, 8)}</td>
                      <td className="px-4 py-2">{lot.acquired_date ? formatDateDisplay(lot.acquired_date) : "—"}</td>
                      <td className="px-4 py-2">{formatDateDisplay(lot.sold_date)}</td>
                      <td className="px-4 py-2 text-right font-mono">{formatQuantity(lot.quantity)}</td>
                      <td className="px-4 py-2 text-right">{formatCurrencyLocale(lot.basis, lot.currency)}</td>
                      <td className="px-4 py-2 text-right">{formatCurrencyLocale(lot.proceeds, lot.currency)}</td>
                      <td className={`px-4 py-2 text-right font-medium ${pnlColorClass(lot.gain_loss)}`}>
                        {formatCurrencyLocale(lot.gain_loss, lot.currency)}
                      </td>
                      <td className="px-4 py-2 text-right">{lot.holding_period ?? "—"}</td>
                    </tr>
                  ))
                ) : (
                  <tr><td className="px-4 py-6 text-center text-muted" colSpan={8}>No realized lots recorded.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
