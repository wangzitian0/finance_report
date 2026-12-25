"use client";

import { ConfidenceBadge, StatusBadge } from "@/components/ui";
import type {
  BankStatementTransaction,
  BankStatement,
  BalanceValidationResult,
  BrokerageImportResponse,
  CaliberObservation,
  CaliberReconciliation,
  MoneyValue,
} from "@/lib/types";
import { useState, useEffect, useRef } from "react";
import Link from "next/link";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { formatCategoryLabel, getCategoriesForDirection } from "@/lib/extraction/categories";
import { confidenceLabel, institutionLabel, statementDisplayTitle } from "@/lib/statusLabels";
import { DetailDialog } from "@/components/ui/Overlay";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { MessageSquareText, Check } from "lucide-react";
import { apiOperation, apiOperationDownload } from "@/lib/api";
import { invalidateLedgerDerivedQueries } from "@/lib/queryClient";
import { useToast } from "@/components/ui/Toast";
import { PENDING_CHAT_PROMPT_KEY } from "@/lib/advisor/chatStorage";

/**
 * The confidence badge of one statement row, in the statement table and in the low-confidence
 * review modal (#2647). The tier wins over the coarse confidence. A row with neither is "Not
 * rated": it is not shown as low.
 */
export function RowConfidenceBadge({ txn }: { txn: Pick<BankStatementTransaction, "confidence_tier" | "confidence" | "to_confirm"> }) {
  if (txn.to_confirm) return <span className="badge badge-warning" title="In the reports as general income or spending until you name it">To confirm</span>;
  if (txn.confidence_tier) return <ConfidenceBadge tier={txn.confidence_tier} />;
  if (txn.confidence) {
    const variant = txn.confidence === "high" ? "badge-success" : txn.confidence === "medium" ? "badge-warning" : "badge-error";
    return <span className={`badge ${variant}`}>{txn.confidence}</span>;
  }
  return <span className="badge badge-muted">Not rated</span>;
}

export type Transaction = BankStatementTransaction;

export interface EnvelopeDraft {
  /** The reviewer states it when the source misses the institution (#3167). */
  institution?: string;
  accountId: string;
  currency: string;
  periodStart: string;
  periodEnd: string;
  openingBalance: string;
  closingBalance: string;
  rationale: string;
}

export interface CustodyAccount {
  id: string;
  name: string;
  currency: string;
  type?: string;
  is_active?: boolean;
}

export function BalanceIndicator({ openingBalance, closingBalance, validationResult, currency }: {
  openingBalance: MoneyValue | null; closingBalance: MoneyValue | null; validationResult: BalanceValidationResult | null; currency: string;
}) {
  const openingKnown = openingBalance !== null && openingBalance !== undefined;
  const closingBalancedKnown = closingBalance !== null && closingBalance !== undefined;
  const closingValid = validationResult?.closing_match ?? false;
  const closingKnown = (validationResult?.closing_balance ?? null) !== null;
  const hasCrossPeriodGap =
    validationResult?.cross_period_match === false && Boolean(validationResult?.cross_period_delta);
  const priorPeriodDelta = validationResult?.cross_period_delta ?? validationResult?.opening_delta ?? "0.00";
  return (
    <div className="mb-4 space-y-2">
      <div className="grid grid-cols-1 lg:grid-cols-4 gap-4">
        <div className="card p-4"><div className="text-xs text-muted mb-1">Opening Balance</div><div className="text-lg font-semibold">{openingKnown ? formatCurrencyLocale(openingBalance, currency) : "—"}</div></div>
        <div className="card p-4"><div className="text-xs text-muted mb-1">Closing Balance</div><div className="text-lg font-semibold">{closingBalancedKnown ? formatCurrencyLocale(closingBalance, currency) : "—"}</div></div>
        <div className="card p-4"><div className="text-xs text-muted mb-1">Calculated Closing</div><div className="text-lg font-semibold">{validationResult ? formatCurrencyLocale(validationResult.calculated_closing, currency) : "—"}</div></div>
        <div className="card p-4">
          <div className="text-xs text-muted mb-2">Balance Validation</div>
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-3">
              <span className={`text-sm font-medium ${!openingKnown ? "text-muted" : hasCrossPeriodGap ? "text-[var(--warning)]" : "text-[var(--success)]"}`}>
                {!openingKnown ? "Opening Unknown" : hasCrossPeriodGap ? "Prior Gap (3198)" : "Opening Anchored"}
              </span>
              <span className="text-xs text-muted">Prior Δ: {priorPeriodDelta}</span>
            </div>
            <div className="flex items-center justify-between gap-3">
              <span className={`text-sm font-medium ${!closingKnown ? "text-muted" : closingValid ? "text-[var(--success)]" : "text-[var(--error)]"}`}>Closing {!closingKnown ? "Unknown" : closingValid ? "Valid" : "Mismatch"}</span>
              <span className="text-xs text-muted">Closing Δ: {validationResult?.closing_delta || "?"}</span>
            </div>
          </div>
        </div>
      </div>
      {hasCrossPeriodGap && (
        <div role="note" className="rounded-md border border-[var(--accent)]/30 bg-[var(--background-muted)]/50 px-3 py-2 text-xs text-muted">
          Cross-period gap from prior closing balance{validationResult?.previous_period_end ? ` (${validationResult.previous_period_end})` : ""}:{" "}
          <span className="font-medium text-[var(--foreground)]">{validationResult?.cross_period_delta} {currency}</span>.{" "}
          Statement balances are anchored directly; any inter-statement gap is tracked in Unexplained Statement Gap Equity (3198) until intermediate statements are uploaded.
        </div>
      )}
    </div>
  );
}

const CALIBER_LABELS: Record<string, string> = {
  header_summary: "Header Summary",
  line_items: "Line Items",
  page_checkpoints: "Page Checkpoints",
  targeted_page: "Targeted Page",
  reconciled: "Reconciled",
};

export function MultiCaliberWorksheet({
  caliberObservations = [],
  caliberReconciliation = null,
  statementStatus = "parsed",
  activeRun = false,
  reparsePending = false,
  onReextractPages,
}: {
  caliberObservations?: readonly CaliberObservation[];
  caliberReconciliation?: CaliberReconciliation | null;
  statementStatus?: string;
  activeRun?: boolean;
  reparsePending?: boolean;
  onReextractPages?: (pages: number[]) => void;
}) {
  if (caliberObservations.length === 0 && !caliberReconciliation) return null;
  const discrepancyPages = caliberReconciliation?.discrepancy_pages ?? [];
  const agreed = caliberReconciliation?.agreed ?? true;
  const canReextract =
    Boolean(onReextractPages) &&
    discrepancyPages.length > 0 &&
    !activeRun &&
    !reparsePending &&
    statementStatus !== "parsing" &&
    statementStatus !== "approved";

  return (
    <section data-testid="multicaliber-worksheet" className="mb-4 card p-4">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
        <div>
          <h3 className="text-sm font-semibold text-[var(--foreground)]">Multi-Caliber Verification Worksheet (V1)</h3>
          <p className="text-xs text-muted">Independent extraction calibers persisted before ledger approval.</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {caliberReconciliation && (
            <span
              data-testid="multicaliber-verdict-badge"
              className={`badge ${agreed ? "badge-success" : "badge-warning"}`}
            >
              {agreed
                ? "Calibers Agreed"
                : discrepancyPages.length > 0
                  ? `Discrepancy on pages ${discrepancyPages.join(", ")}`
                  : "Needs Review"}
            </span>
          )}
          {onReextractPages && discrepancyPages.length > 0 && (
            <button
              type="button"
              data-testid="reextract-discrepancy-pages"
              onClick={() => onReextractPages(discrepancyPages)}
              disabled={!canReextract}
              className="btn-secondary btn-sm disabled:opacity-50"
            >
              {reparsePending ? "Re-extracting…" : `Re-extract page${discrepancyPages.length > 1 ? "s" : ""} ${discrepancyPages.join(", ")}`}
            </button>
          )}
        </div>
      </div>

      {caliberReconciliation && (caliberReconciliation.review_reasons?.length ?? 0) > 0 && (
        <ul className="mb-3 space-y-1 rounded border border-[var(--warning)]/30 bg-[var(--warning-muted)]/40 px-3 py-2 text-xs text-[var(--foreground)]">
          {(caliberReconciliation.review_reasons ?? []).map((reason, idx) => (
            <li key={`${reason}-${idx}`}>{reason}</li>
          ))}
        </ul>
      )}

      {caliberObservations.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="border-b border-[var(--border)] text-left text-muted">
              <tr>
                <th className="py-1.5 pr-3">Caliber</th>
                <th className="py-1.5 pr-3">Pages</th>
                <th className="py-1.5 pr-3">Opening</th>
                <th className="py-1.5 pr-3">Closing</th>
                <th className="py-1.5 pr-3 text-right">Rows</th>
                <th className="py-1.5">Digest</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {caliberObservations.map((obs) => (
                <tr key={obs.content_digest} data-testid={`caliber-row-${obs.caliber}`}>
                  <td className="py-2 pr-3 font-medium whitespace-nowrap">
                    {CALIBER_LABELS[obs.caliber] ?? obs.caliber}
                  </td>
                  <td className="py-2 pr-3 text-muted whitespace-nowrap">
                    {(obs.page_numbers?.length ?? 0) > 0 ? obs.page_numbers?.join(", ") : "—"}
                  </td>
                  <td className="py-2 pr-3 whitespace-nowrap">{obs.opening_balance ?? "—"}</td>
                  <td className="py-2 pr-3 whitespace-nowrap">{obs.closing_balance ?? "—"}</td>
                  <td className="py-2 pr-3 text-right">{obs.transaction_count ?? 0}</td>
                  <td className="py-2 font-mono text-muted">{obs.content_digest.slice(0, 12)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function ReviewActionBar({ onApprove, onReject, actionLoading, balanceValid, statementStatus = "completed", approvalBlockedReason = null, onResolveConflicts, onReparse, reparsePending = false }: {
  onApprove: () => void; onReject: () => void; actionLoading: boolean; balanceValid: boolean; statementStatus?: string; approvalBlockedReason?: string | null; onResolveConflicts?: () => void; onReparse?: () => void; reparsePending?: boolean;
}) {
  const isParsing = statementStatus === "parsing";
  const blockedByReview = Boolean(approvalBlockedReason);
  const blockedByConflicts = blockedByReview && Boolean(onResolveConflicts);
  const blockedByBalance = !isParsing && !blockedByReview && !balanceValid;
  const isBlocked = isParsing || blockedByReview || blockedByBalance;
  const reason = isParsing ? "Approve is paused — extraction is in progress."
    : blockedByConflicts ? "Approve is paused — an approved statement of another account holds the same rows. Look at them before approving."
    : blockedByReview ? (approvalBlockedReason || "Approve is paused until the required review is complete.")
    : blockedByBalance ? "Approve is paused — this statement's closing balance doesn't match its transactions. Re-parsing usually fixes this." : "";
  return (
    <div className="flex w-full flex-col gap-2 sm:w-auto sm:items-end">
      <div className="grid w-full grid-cols-2 gap-2 sm:flex sm:w-auto sm:items-center">
        <button type="button" onClick={onReject} disabled={actionLoading} className="btn-secondary text-[var(--error)] border-[var(--error)]/30 hover:bg-[var(--error-muted)]">Reject</button>
        <button type="button" onClick={onApprove} disabled={actionLoading || isBlocked} className="btn-primary disabled:opacity-50 disabled:cursor-not-allowed" title={reason}>{actionLoading ? "Processing..." : "Approve"}</button>
      </div>
      {isBlocked && (
        <div role="status" className="flex w-full flex-col gap-2 rounded-md border border-[var(--warning)]/30 bg-[var(--warning-muted)] p-3 text-sm sm:max-w-sm">
          <p className="text-[var(--foreground)]">{reason}</p>
          {blockedByConflicts && onResolveConflicts && <button type="button" onClick={onResolveConflicts} className="btn-secondary btn-sm self-start">See the same rows</button>}
          {blockedByBalance && onReparse && <button type="button" onClick={onReparse} disabled={reparsePending} className="btn-secondary btn-sm self-start disabled:opacity-50">{reparsePending ? "Re-parsing…" : "Re-parse statement"}</button>}
        </div>
      )}
    </div>
  );
}

type OtherStatementMatch = { statement_id: string; account_name: string; matched_rows: number; total_rows: number };

/** Lists the approved statements of other accounts that hold these rows (#2917). The reviewer says that this is a different account. */
export function ConflictResolutionDialog({ isOpen, onClose, otherStatementMatches, onResolve, isResolving = false }: {
  isOpen: boolean; onClose: () => void; otherStatementMatches: OtherStatementMatch[]; onResolve?: () => void; isResolving?: boolean;
}) {
  const empty = otherStatementMatches.length === 0;
  return (
    <DetailDialog isOpen={isOpen} onClose={onClose} title="Same rows on another account" maxWidth="max-w-2xl">
      {empty ? (
        <div className="text-center py-8 text-muted"><p>No other account holds the rows of this statement.</p></div>
      ) : (
        <div className="space-y-2">{otherStatementMatches.map((m) => (
          <div key={m.statement_id} className="p-3 border border-[var(--border)] rounded bg-[var(--background-muted)]/30 text-sm">
            {m.matched_rows} of {m.total_rows} rows equal an approved statement of <span className="font-medium">{m.account_name}</span>. If this is the same account, reject this statement. <Link href={`/statements/${m.statement_id}`} className="underline">Open that statement</Link>
          </div>
        ))}</div>
      )}
      <div className="mt-6 flex justify-end gap-2 border-t border-[var(--border)] pt-4">
        <button type="button" onClick={onClose} className="btn-secondary">Close</button>
        {!empty && <button type="button" className="btn-primary" disabled={isResolving || !onResolve} onClick={() => onResolve?.()}>{isResolving ? "Confirming…" : "These rows are different transactions. Continue."}</button>}
      </div>
    </DetailDialog>
  );
}

/** Whether the name of an account states this account number, as in "Bank ••1234". */
export function carriesAccountNumber(name: string, number: string): boolean {
  const wanted = number.toUpperCase();
  // "xx1234", "XXXX1234" and a full number, also grouped as "001-900-1234", name the account that ends so.
  const words = name.toUpperCase().replace(/(\d)[- ](?=\d)/g, "$1").split(/[^0-9A-Z]+/);
  return words.some((word) => word.endsWith(wanted) && /^[X\d]*$/.test(word.slice(0, -wanted.length)));
}

export function SourceEnvelopeConfirmation({ requiresEnvelopeConfirmation, requiresOtherSourceReview, sourceMissingFacts, missingFactLabels, envelopeDraft, onDraftChange, custodyAccounts, onConfirm, isPending, reviewedEnvelope, onCreateAccount, isCreatingAccount = false, defaultAccountName = "", accountNumber = "" }: {
  requiresEnvelopeConfirmation: boolean; requiresOtherSourceReview: boolean; sourceMissingFacts: string[]; missingFactLabels: Record<string, string>; envelopeDraft: EnvelopeDraft; onDraftChange: (u: (p: EnvelopeDraft) => EnvelopeDraft) => void; custodyAccounts: CustodyAccount[]; onConfirm: () => void; isPending: boolean; reviewedEnvelope?: unknown | null; onCreateAccount?: (name: string) => void; isCreatingAccount?: boolean; defaultAccountName?: string; accountNumber?: string;
}) {
  const [newAccountName, setNewAccountName] = useState(defaultAccountName);
  const targetCurrency = envelopeDraft.currency.trim().toUpperCase();
  const matchingCustodyAccounts = targetCurrency
    ? custodyAccounts.filter((a) => a.currency?.toUpperCase() === targetCurrency)
    : custodyAccounts;
  // With nothing selected, the statement can be of an account that does not exist yet.
  const canCreateAccount = Boolean(onCreateAccount) && (matchingCustodyAccounts.length === 0 || !envelopeDraft.accountId);
  const needsInstitution = sourceMissingFacts.includes("institution");
  const isComplete = (!needsInstitution || Boolean(envelopeDraft.institution?.trim())) && Boolean(envelopeDraft.accountId && envelopeDraft.currency && envelopeDraft.periodStart && envelopeDraft.periodEnd && envelopeDraft.openingBalance && envelopeDraft.closingBalance && envelopeDraft.rationale.trim());
  const missingText = sourceMissingFacts.map((f) => missingFactLabels[f] || f).join(", ");
  return (
    <>
      {requiresEnvelopeConfirmation && (
        <section className="mb-4 rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-4" aria-labelledby="source-envelope-heading">
          <div className="mb-3">
            <h2 id="source-envelope-heading" className="font-semibold">{sourceMissingFacts.length ? "Confirm missing source facts" : "Confirm source facts"}</h2>
            <p className="mt-1 text-sm text-muted">{sourceMissingFacts.length ? `This source did not declare ${missingText}. Confirm only facts you can support from the original document or export.` : "This statement needs your confirmation before it can be used. Check the transaction list, account, dates, and balances against the original document. Known source facts must remain unchanged."}</p>
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            {needsInstitution && (
              <label className="text-sm font-medium md:col-span-2" htmlFor="statement-institution">Institution<input id="statement-institution" required maxLength={100} value={envelopeDraft.institution ?? ""} onChange={(e) => onDraftChange((c) => ({ ...c, institution: e.target.value }))} className="input mt-1 w-full" placeholder="The bank or card issuer that the document prints" /></label>
            )}
            <label className="text-sm font-medium" htmlFor="custody-account">Custody account
              <select id="custody-account" value={envelopeDraft.accountId} onChange={(e) => onDraftChange((c) => ({ ...c, accountId: e.target.value }))} className="input mt-1 w-full">
                <option value="">Select an asset account</option>
                {matchingCustodyAccounts.map((a) => <option key={a.id} value={a.id}>{a.name} ({a.currency})</option>)}
              </select>
            </label>
            {canCreateAccount && (
              <div className="rounded-md border border-[var(--border)] p-2 text-sm md:col-span-2">
                <span className="block text-xs text-muted">
                  {custodyAccounts.length === 0
                    ? `You have no asset account yet. Create one for this statement${targetCurrency ? ` in ${targetCurrency}` : ""}.`
                    : matchingCustodyAccounts.length === 0
                      ? `No ${targetCurrency} asset account exists yet. Create one for this statement in ${targetCurrency}.`
                      : `Select the account of this statement${accountNumber ? ` (number ending ${accountNumber})` : ""} above, or create it.`}
                </span>
                <span className="mt-2 flex gap-2">
                  <input id="new-custody-account-name" aria-label="New account name" value={newAccountName} onChange={(e) => setNewAccountName(e.target.value)} className="input w-full" placeholder="e.g., DBS Savings" />
                  <button type="button" onClick={() => onCreateAccount?.(newAccountName.trim())} disabled={isCreatingAccount || !newAccountName.trim() || !envelopeDraft.currency} className="btn-secondary whitespace-nowrap disabled:cursor-not-allowed disabled:opacity-50">{isCreatingAccount ? "Creating..." : "Create account"}</button>
                </span>
              </div>
            )}
            <label className="text-sm font-medium" htmlFor="statement-currency">Statement currency<input id="statement-currency" value={envelopeDraft.currency} onChange={(e) => onDraftChange((c) => ({ ...c, currency: e.target.value.toUpperCase() }))} className="input mt-1 w-full" maxLength={3} placeholder="SGD" /></label>
            <label className="text-sm font-medium" htmlFor="period-start">Period start<input id="period-start" type="date" value={envelopeDraft.periodStart} onChange={(e) => onDraftChange((c) => ({ ...c, periodStart: e.target.value }))} className="input mt-1 w-full" /></label>
            <label className="text-sm font-medium" htmlFor="period-end">Period end<input id="period-end" type="date" value={envelopeDraft.periodEnd} onChange={(e) => onDraftChange((c) => ({ ...c, periodEnd: e.target.value }))} className="input mt-1 w-full" /></label>
            <label className="text-sm font-medium" htmlFor="opening-balance">Opening balance<input id="opening-balance" inputMode="decimal" value={envelopeDraft.openingBalance} onChange={(e) => onDraftChange((c) => ({ ...c, openingBalance: e.target.value }))} className="input mt-1 w-full" /></label>
            <label className="text-sm font-medium" htmlFor="closing-balance">Closing balance<input id="closing-balance" inputMode="decimal" value={envelopeDraft.closingBalance} onChange={(e) => onDraftChange((c) => ({ ...c, closingBalance: e.target.value }))} className="input mt-1 w-full" /></label>
          </div>
          <label className="mt-3 block text-sm font-medium" htmlFor="envelope-rationale">Why are these facts confirmed?<textarea id="envelope-rationale" value={envelopeDraft.rationale} onChange={(e) => onDraftChange((c) => ({ ...c, rationale: e.target.value }))} className="input mt-1 min-h-20 w-full" placeholder="State the page, export header, or other source evidence used." /></label>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button type="button" onClick={onConfirm} disabled={isPending || !isComplete} className="btn-primary disabled:cursor-not-allowed disabled:opacity-50">{isPending ? "Confirming..." : "Confirm statement details"}</button>
            <button type="button" onClick={() => onDraftChange((c) => ({ ...c, rationale: "Confirmed statement header and opening/closing balances against source file" }))} className="btn-secondary btn-sm">Use standard confirmation note</button>
          </div>
        </section>
      )}
      {requiresOtherSourceReview && (
        <section className="mb-4 rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-4" aria-labelledby="source-review-required-heading">
          <h2 id="source-review-required-heading" className="font-semibold">Source review required</h2>
          <p className="mt-1 text-sm text-muted">{missingText} cannot be confirmed by a cash statement check. Re-parse the source or use the review path that owns those facts.</p>
        </section>
      )}
      {Boolean(reviewedEnvelope) && <p className="mb-4 rounded-md border border-[var(--success)]/30 bg-[var(--success-muted)] p-3 text-sm">Statement details confirmed and linked to the current extraction result.</p>}
    </>
  );
}

const CONFIDENCE_TIER_RANK: Record<string, number> = { LOW: 0, MEDIUM: 1, HIGH: 2, TRUSTED: 3, DETERMINISTIC: 3 };
const CONFIDENCE_RANK: Record<string, number> = { low: 0, medium: 1, high: 2 };

/**
 * The confidence rank of a row: 0 is low. The tier wins over the coarse confidence, as the badge
 * shows. Null is a row with no known tier and no confidence: it is not rated, not low.
 */
export function confidenceRank(txn: Pick<Transaction, "confidence_tier" | "confidence">): number | null {
  if (txn.confidence_tier && txn.confidence_tier in CONFIDENCE_TIER_RANK) return CONFIDENCE_TIER_RANK[txn.confidence_tier];
  if (txn.confidence && txn.confidence in CONFIDENCE_RANK) return CONFIDENCE_RANK[txn.confidence];
  return null;
}

/**
 * A row of the statement table with its 1-based position in the source document (#2679).
 */
export interface OrderedStatementRow<T> {
  txn: T;
  sourceRow: number;
  /** True for a row to confirm and for a low-confidence row: it is above the other rows. */
  pinned: boolean;
}

/**
 * The rows to confirm and the low-confidence rows on top, in source-row order, then every other row in source-row
 * order (#2647, #2679). No other row moves. An unrated row is not low.
 */
export function pinLowConfidenceRows<
  T extends Pick<Transaction, "confidence_tier" | "confidence"> & { to_confirm?: boolean; source_row?: number | null },
>(
  rows: readonly T[],
): OrderedStatementRow<T>[] {
  const numbered = rows
    .map((txn, index) => {
      const sourceRow =
        typeof txn.source_row === "number" && txn.source_row >= 1 ? txn.source_row : index + 1;
      return {
        txn,
        sourceRow,
        pinned: txn.to_confirm === true || confidenceRank(txn) === 0,
        originalIndex: index,
      };
    })
    .sort((a, b) => a.sourceRow - b.sourceRow || a.originalIndex - b.originalIndex)
    .map(({ originalIndex: _originalIndex, ...row }) => {
      void _originalIndex;
      return row;
    });
  return [...numbered.filter((row) => row.pinned), ...numbered.filter((row) => !row.pinned)];
}

/**
 * The 1-based source-row position of a pinned row ("Row 6 of 6", #2679).
 */
function DateRowNumber({ row, total }: { row: OrderedStatementRow<Transaction>; total: number }) {
  if (!row.pinned) return null;
  return <span data-testid="date-row-number" className="text-xs text-muted">{`Row ${row.sourceRow} of ${total}`}</span>;
}

export function TransactionTable({ transactions, currency, onSelectTransaction, statementStatus }: { transactions: Transaction[]; currency: string; onSelectTransaction?: (txn: Transaction) => void; statementStatus?: string }) {
  const rows = pinLowConfidenceRows(transactions ?? []);
  const toConfirmCount = rows.filter(({ txn }) => txn.to_confirm).length;
  const lowCount = rows.filter(({ txn, pinned }) => pinned && !txn.to_confirm).length;
  const renderStatus = (txn: Transaction) => <StatusBadge status={statementStatus === "approved" ? "matched" : (txn.status ?? "pending")} variants={{ pending: "warning", matched: "success", unmatched: "error" }} />;
  const renderConf = (txn: Transaction) => <RowConfidenceBadge txn={txn} />;
  return (
    <div className="card flex h-full min-h-0 min-w-0 max-w-full flex-col overflow-hidden">
      <div className="card-header flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <h3 className="text-sm font-medium">Transactions</h3>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {toConfirmCount > 0 && <span data-testid="to-confirm-count" className="badge badge-warning">{`${toConfirmCount} to confirm · shown first`}</span>}
          {lowCount > 0 && <span data-testid="low-confidence-count" className="badge badge-error">{`${lowCount} low confidence · shown first`}</span>}
          {/* The other rows keep the source-document order (#2679). */}
          <span className="text-muted">{rows.length > 0 ? `${rows.length} total · in statement order` : "0 total"}</span>
        </div>
      </div>
      {/* The mobile list grows with the page: one page scroll, no inner scroll box (#2647). */}
      <div data-testid="stage1-mobile-transaction-list" className="min-w-0 divide-y divide-[var(--border)] md:hidden">
        {rows.map((row) => {
          const { txn } = row;
          const cat = formatCategoryLabel(txn.category ?? txn.proposed_category);
          return (
            <article key={txn.id} data-testid={`stage1-mobile-transaction-card-${txn.id}`} className="min-w-0 space-y-4 p-4">
              <div className="flex min-w-0 items-start justify-between gap-3">
                <div className="min-w-0 flex-1"><p className="text-xs font-medium uppercase text-muted">Transaction</p><p className="mt-1 break-words font-medium">{txn.description}</p>{cat && <span className="mt-1 inline-block rounded-full bg-[var(--background-muted)] px-2 py-0.5 text-xs font-medium text-[var(--foreground)]">{cat}</span>}<div><DateRowNumber row={row} total={rows.length} /></div></div>
                <div className="flex-shrink-0">{renderConf(txn)}</div>
              </div>
              <div className="grid grid-cols-1 gap-3 text-sm">
                <div><span className="block text-xs font-medium uppercase text-muted">Date</span><p>{txn.txn_date}</p></div>
                <div><span className="block text-xs font-medium uppercase text-muted">Direction</span><p>{txn.direction}</p></div>
                <p className={`min-w-0 break-words text-right text-sm font-semibold ${txn.direction === "IN" ? "text-[var(--success)]" : "text-[var(--error)]"}`}>{txn.direction === "IN" ? "+" : "-"}{formatCurrencyLocale(txn.amount, txn.currency || currency)}</p>
              </div>
              {onSelectTransaction && <div className="pt-2 border-t border-[var(--border)]/50"><button type="button" onClick={() => onSelectTransaction(txn)} className="btn-secondary btn-sm w-full text-xs">Review / Fix</button></div>}
            </article>
          );
        })}
      </div>
      <div data-testid="stage1-desktop-transaction-region" className="hidden min-h-0 flex-1 overflow-y-auto overflow-x-hidden md:block">
        <table className="table-fixed border-collapse text-sm" style={{ width: onSelectTransaction ? "calc(100% - 16px)" : "calc(100% - 4px)" }}>
          <thead className="sticky top-0 bg-[var(--background)]"><tr className="border-b border-[var(--border)]"><th className="text-left px-4 py-2 font-medium w-24">Date</th><th className="text-left px-4 py-2 font-medium">Description</th><th className="text-right px-4 py-2 font-medium w-32">Amount</th><th className="text-center px-4 py-2 font-medium w-24">Confidence</th>{onSelectTransaction && <th className="text-right px-2 py-2 font-medium w-16">Action</th>}</tr></thead>
          <tbody className="divide-y divide-[var(--border)]">
            {rows.map((row) => {
              const { txn } = row;
              const cat = formatCategoryLabel(txn.category ?? txn.proposed_category);
              return (
                <tr key={txn.id} className="hover:bg-[var(--background-muted)]/50 group">
                  <td className="px-4 py-2 whitespace-nowrap">{txn.txn_date}</td>
                  <td className="px-4 py-2"><div className="break-words" title={txn.description}>{txn.description}</div><div className="mt-0.5 flex flex-wrap items-center gap-1">{cat && <span className="inline-block rounded-full bg-[var(--background-muted)] px-2 py-0.5 text-xs font-medium text-[var(--foreground)]">{cat}</span>}{statementStatus && renderStatus(txn)}<DateRowNumber row={row} total={rows.length} /></div></td>
                  <td className={`px-4 py-2 text-right font-medium whitespace-nowrap ${txn.direction === "IN" ? "text-[var(--success)]" : "text-[var(--error)]"}`}>{txn.direction === "IN" ? "+" : "-"}{formatCurrencyLocale(txn.amount, txn.currency || currency)}</td>
                  <td className="px-4 py-2 text-center">{renderConf(txn)}</td>
                  {onSelectTransaction && <td className="px-2 py-2 text-right whitespace-nowrap"><button type="button" onClick={() => onSelectTransaction(txn)} className="rounded px-2 py-1 text-xs font-medium text-[var(--accent)] hover:bg-[var(--accent)]/10">Review</button></td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function StatementHeader({ statement, canImport, canDelete = true, importLoading, deleteLoading = false, onBrokerageImport, onDelete, formatCode, formatPeriod }: {
  statement: BankStatement; canImport: boolean; canDelete?: boolean; importLoading: boolean; deleteLoading?: boolean; onBrokerageImport: () => void; onDelete?: () => void; formatCode: (c?: string | null) => string; formatPeriod: (s?: string | null, e?: string | null, missing?: string) => string;
}) {
  return (
    <div className="page-header flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
      <div className="flex-1 min-w-0 w-full">
        <div className="flex flex-wrap items-center gap-3 mb-2">
          <h1 className="page-title truncate">{statementDisplayTitle(statement)}</h1>
          <StatusBadge status={statement.status} variants={{ approved: "success", rejected: "error", parsed: "warning" }} />
          {statement.original_filename && <span data-testid="statement-original-filename-badge" className="inline-flex items-center rounded-md border border-[var(--border)] bg-[var(--background-muted)] px-2.5 py-0.5 text-xs font-medium text-[var(--foreground-muted)]">Source file: {statement.original_filename}</span>}
        </div>
        <p className="page-description">{institutionLabel(statement.institution)} • {formatCode(statement.currency)} • {formatPeriod(statement.period_start, statement.period_end, statement.status === "parsing" ? "Parsing..." : undefined)}{statement.confidence_score != null && <> • Confidence {statement.confidence_score}% ({confidenceLabel(statement.confidence_score)})</>}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {canImport && <button type="button" onClick={onBrokerageImport} disabled={importLoading} className="btn-secondary flex items-center gap-2" aria-label="Import brokerage positions to portfolio">{importLoading ? "Importing..." : "Import to Portfolio"}</button>}
        {canDelete && onDelete && <button type="button" onClick={onDelete} disabled={deleteLoading} className="btn-secondary text-[var(--error)] border-[var(--error)]/30 hover:bg-[var(--error-muted)] flex items-center gap-2" aria-label="Delete statement">Delete</button>}
      </div>
    </div>
  );
}

export function BrokerageImportResultBanner({ importResult }: { importResult: BrokerageImportResponse }) {
  return (
    <div className="mb-4 p-4 border border-[var(--success)]/30 bg-[var(--success-muted)] rounded-lg" data-testid="import-result-banner">
      <div className="font-medium text-[var(--success)] mb-2">Brokerage positions imported successfully</div>
      <div className="text-sm space-y-0.5 mb-3">
        <div><span className="text-muted">Broker:</span> <span className="font-medium">{importResult.broker}</span></div>
        <div><span className="text-muted">Positions parsed:</span> <span className="font-medium">{importResult.parsed_positions}</span></div>
        <div><span className="text-muted">New holdings created:</span> <span className="font-medium">{importResult.created_atomic_positions}</span></div>
        <div><span className="text-muted">Holdings reconciled:</span> <span className="font-medium">{importResult.reconcile_created + importResult.reconcile_updated}</span></div>
        {importResult.skipped > 0 && <div><span className="text-muted">Skipped:</span> <span className="font-medium">{importResult.skipped}</span></div>}
      </div>
      <Link href="/portfolio" className="btn-secondary text-sm" aria-label="View portfolio after import">View Portfolio →</Link>
    </div>
  );
}

/** The categories that pay a debt, and the intent that books such a row on the account that a person names. */
const DEBT_INTENTS: Partial<Record<string, "card_repayment" | "loan_principal">> = {
  CARD_REPAYMENT: "card_repayment",
  LOAN_PRINCIPAL: "loan_principal",
};

export interface LowConfidenceReviewModalProps {
  isOpen: boolean;
  onClose: () => void;
  transaction: BankStatementTransaction | null;
  currency?: string;
  onSuccess?: () => void;
}

export function LowConfidenceReviewModal({ isOpen, onClose, transaction, currency = "SGD", onSuccess }: LowConfidenceReviewModalProps) {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [category, setCategory] = useState("");
  const [debtAccountId, setDebtAccountId] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const categorySelectRef = useRef<HTMLSelectElement>(null);
  const rowCurrency = transaction?.currency || currency;
  const debtIntent = DEBT_INTENTS[category];
  const { data: debtAccounts = [] } = useQuery({
    queryKey: ["accounts", "debts", rowCurrency],
    queryFn: async () => {
      const { items } = await apiOperation("list_accounts_accounts_get", { query: { is_active: true, account_type: "LIABILITY", limit: 500 } });
      return items.filter((account) => account.currency === rowCurrency);
    },
    enabled: isOpen && debtIntent !== undefined,
  });

  useEffect(() => {
    if (isOpen && transaction) {
      const initialCat = String(transaction.proposed_category ?? transaction.category ?? "").trim();
      const available = getCategoriesForDirection(transaction.direction);
      const matched = available.find((opt) => opt.value === initialCat.toUpperCase() || opt.label.toLowerCase() === initialCat.toLowerCase());
      setCategory(matched ? matched.value : initialCat);
      setDebtAccountId("");
      setError(null);
      setSaving(false);
      setTimeout(() => categorySelectRef.current?.focus(), 50);
    }
  }, [isOpen, transaction]);

  if (!isOpen || !transaction) return null;

  const availableCategories = getCategoriesForDirection(transaction.direction);
  const isPositive = transaction.direction === "IN";
  const displayCurrency = rowCurrency;
  const chatPrompt = `Please analyze this transaction: '${transaction.description}', amount: ${transaction.amount} ${displayCurrency} (${isPositive ? "Income" : "Expense"}) on ${transaction.txn_date}. What is the recommended accounting category and should it be considered a personal or business expense?`;

  const handleSave = async (e?: React.FormEvent | React.MouseEvent) => {
    e?.preventDefault();
    if (saving) return;
    const trimmed = category.trim();
    if (!trimmed) { setError("Please select or enter a category."); return; }
    setSaving(true);
    setError(null);
    try {
      if (debtIntent && debtAccountId) {
        await apiOperation("submit_unmatched_reviewed_disposition_reconciliation_unmatched__txn_id__reviewed_dispositions_post", {
          path: { txn_id: transaction.id },
          body: { intent: debtIntent, counter_account_id: debtAccountId, rationale: "Statement review" },
        });
      } else {
        await apiOperation("create_correction_statements_corrections_post", { body: { transaction_id: transaction.id, corrected_category: trimmed } });
      }
      void invalidateLedgerDerivedQueries(queryClient);
      showToast(`Category updated to "${formatCategoryLabel(trimmed)}"`, "success");
      onSuccess?.();
      onClose();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to record correction.";
      setError(msg);
      showToast(msg, "error");
    } finally {
      setSaving(false);
    }
  };

  // DetailDialog closes on Escape, backdrop and the X button: none of them may interrupt a save.
  const handleClose = () => { if (!saving) onClose(); };

  const handleAskAi = () => {
    try { sessionStorage.setItem(PENDING_CHAT_PROMPT_KEY, chatPrompt); } catch { /* ignore */ }
    router.push("/chat");
  };

  return (
    <DetailDialog isOpen onClose={handleClose} title="Review Low-Confidence Transaction">
      <p className="text-xs text-muted">Confirm or adjust the extracted economic classification</p>
      <div className="mt-4 rounded-lg border border-[var(--border)] bg-[var(--background-muted)]/40 p-3.5 space-y-2">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0 flex-1"><p className="text-xs text-muted">Description</p><p className="font-medium text-sm break-words">{transaction.description}</p></div>
          <div className="text-right flex-shrink-0"><p className="text-xs text-muted">Amount</p><p className={`text-sm font-semibold tabular-nums ${isPositive ? "text-[var(--success)]" : "text-[var(--error)]"}`}>{isPositive ? "+" : "-"}{formatCurrencyLocale(transaction.amount, displayCurrency)}</p></div>
        </div>
        <div className="flex items-center justify-between gap-2 pt-1 border-t border-[var(--border)]/60 text-xs">
          <span className="text-muted">Date: {transaction.txn_date}</span>
          <div className="flex items-center gap-1.5"><span className="text-muted">Confidence:</span><RowConfidenceBadge txn={transaction} /></div>
        </div>
      </div>
      <form onSubmit={handleSave} className="mt-4 space-y-4">
        <div>
          <label htmlFor="corrected-category-input" className="block text-xs font-semibold uppercase text-muted mb-1.5">Classification Category</label>
          <select id="corrected-category-input" ref={categorySelectRef} className="input w-full text-sm" value={category} onChange={(e) => { setCategory(e.target.value); setError(null); }} disabled={saving}>
            <option value="">Select a category...</option>
            {availableCategories.map((opt) => (<option key={opt.value} value={opt.value}>{opt.label}</option>))}
          </select>
          {error && <p role="alert" className="mt-1 text-xs text-[var(--error)]">{error}</p>}
        </div>
        {debtIntent && debtAccounts.length > 0 && (
          <div>
            <label htmlFor="debt-account-input" className="block text-xs font-semibold uppercase text-muted mb-1.5">{debtIntent === "card_repayment" ? "Which card (optional)" : "Which loan (optional)"}</label>
            <select id="debt-account-input" className="input w-full text-sm" value={debtAccountId} onChange={(e) => { setDebtAccountId(e.target.value); setError(null); }} disabled={saving}>
              <option value="">Find it from my other statements</option>
              {debtAccounts.map((account) => (<option key={account.id} value={account.id}>{account.name}</option>))}
            </select>
          </div>
        )}
        <div>
          <p className="text-xs text-muted mb-1.5">Suggested categories:</p>
          <div className="flex flex-wrap gap-1.5">
            {availableCategories.map((opt) => {
              const isSelected = category.trim().toUpperCase() === opt.value || category.trim().toLowerCase() === opt.label.toLowerCase();
              return (<button key={opt.value} type="button" onClick={() => { setCategory(opt.value); setError(null); }} className={`rounded-full px-2.5 py-1 text-xs font-medium transition ${isSelected ? "bg-[var(--accent)] text-white" : "bg-[var(--background-muted)] text-[var(--foreground)] hover:bg-[var(--border)]"}`}>{opt.label}</button>);
            })}
          </div>
        </div>
        <div className="flex flex-col gap-2 pt-3 sm:flex-row sm:items-center sm:justify-between border-t border-[var(--border)]">
          <button type="button" onClick={handleAskAi} className="btn-ghost text-xs flex items-center justify-center gap-1.5 text-[var(--accent)] hover:bg-[var(--accent)]/10" title="Open AI Chat Assistant with this transaction context"><MessageSquareText className="h-3.5 w-3.5" /><span>Ask AI Assistant</span></button>
          <div className="flex items-center justify-end gap-2">
            <button type="button" onClick={onClose} disabled={saving} className="btn-secondary text-xs px-3 py-1.5">Cancel</button>
            <button type="submit" onClick={handleSave} disabled={saving || !category.trim()} className="btn-primary text-xs px-4 py-1.5 flex items-center gap-1.5 disabled:opacity-50">
              {saving ? (<><span className="inline-block h-3 w-3 animate-spin rounded-full border-2 border-white border-t-transparent" /><span>Saving...</span></>) : (<><Check className="h-3.5 w-3.5" /><span>Save Correction</span></>)}
            </button>
          </div>
        </div>
      </form>
    </DetailDialog>
  );
}

interface PdfPreviewPaneProps {
  /** Statement whose original document is streamed by the same-origin proxy. */
  statementId: string | null;
  /** Whether an uploaded document exists; avoids a guaranteed 404 fetch. */
  hasDocument?: boolean;
}

/** The upload types that the browser shows inline (`StatementUploader` accepts PDF, PNG, JPG and CSV). */
const INLINE_PREVIEW_EXTENSIONS = new Set(["pdf", "png", "jpg", "jpeg"]);

/**
 * True when the source file has an inline preview (#2647). A CSV export has none: the
 * transaction table shows its content, so the page shows no empty preview panel for it.
 */
export function hasInlinePreview(filename: string | null | undefined): boolean {
  const extension = (filename ?? "").split(".").pop()?.toLowerCase() ?? "";
  return INLINE_PREVIEW_EXTENSIONS.has(extension);
}

type PreviewState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "ready"; url: string; filename: string }
  | { status: "error" };

/**
 * Renders the statement's original document inside the Stage 1 review.
 *
 * #963: the document is fetched from the authenticated, same-origin
 * `/api/statements/{id}/document` endpoint (which carries the Bearer token) and
 * embedded as a `blob:` object URL. A raw iframe pointed at the cross-origin
 * object-storage URL is blocked by the CSP (`frame-src 'self' blob:`), and an
 * iframe GET cannot carry the bearer token anyway, so the blob approach is the
 * only one that both authenticates and satisfies the CSP.
 */
export function PdfPreviewPane({ statementId, hasDocument = true }: PdfPreviewPaneProps) {
  const [state, setState] = useState<PreviewState>({ status: "idle" });

  useEffect(() => {
    if (!statementId || !hasDocument) {
      setState({ status: "idle" });
      return;
    }
    let objectUrl: string | null = null;
    let cancelled = false;
    setState({ status: "loading" });

    apiOperationDownload("get_statement_document_statements__statement_id__document_get", { path: { statement_id: statementId } })
      .then(({ blob, filename }) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setState({ status: "ready", url: objectUrl, filename: filename || "statement.pdf" });
      })
      .catch(() => {
        if (!cancelled) setState({ status: "error" });
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [statementId, hasDocument]);

  const isExpanded = state.status === "ready" || state.status === "loading";

  return (
    <div className={`card flex flex-col min-h-0 ${isExpanded ? "h-full" : "h-auto"}`}>
      <div className="card-header flex items-center justify-between">
        <h3 className="text-sm font-medium">PDF Preview</h3>
        {state.status === "ready" && (
          <div className="flex items-center gap-3">
            <a href={state.url} download={state.filename} data-testid="pdf-download-link" className="text-xs text-[var(--accent)] hover:underline flex items-center gap-1">
              <span>Download PDF</span>
            </a>
            <a href={state.url} target="_blank" rel="noopener noreferrer" className="text-xs text-[var(--accent)] hover:underline flex items-center gap-1">
              <span>Open in new tab</span>
              <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
              </svg>
            </a>
          </div>
        )}
      </div>
      <div className={isExpanded ? "flex-1 p-4 min-h-0" : "p-4"}>
        {state.status === "ready" ? (
          /* #2107: Do not declare sandbox on the PDF iframe. In Chromium, any sandbox
             attribute disables browser plugins including internal PDFium, rendering
             ERR_BLOCKED_BY_CLIENT ("This page has been blocked by Chromium"). The blob URL
             is safe as it is fetched via authenticated same-origin API and governed by
             frame-src 'self' blob: CSP. */
          <iframe src={state.url} className="w-full h-full rounded border" title="Statement PDF preview" referrerPolicy="no-referrer" />
        ) : state.status === "error" ? (
          <div data-testid="pdf-fallback-container" className="w-full flex flex-col items-center justify-center gap-2 text-muted text-center py-4">
            <p className="text-sm">PDF preview could not be loaded</p>
            <p className="text-xs text-muted">The preview could not be rendered inline.</p>
          </div>
        ) : (
          <div className="w-full flex items-center justify-center text-muted py-4 text-sm">
            {state.status === "loading" ? "Loading PDF preview…" : "PDF preview not available"}
          </div>
        )}
      </div>
    </div>
  );
}
