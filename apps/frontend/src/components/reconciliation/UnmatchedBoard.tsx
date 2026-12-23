"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import AccountFormModal from "@/components/accounts/AccountFormModal";
import SplitPartsFields, { emptyPart, isSplitComplete, type SplitPart } from "@/components/reconciliation/SplitPartsFields";
import { apiOperation } from "@/lib/api";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { invalidateLedgerDerivedQueries } from "@/lib/queryClient";
import type { components } from "@/lib/api-types";
import type { Account, BankTransactionSummary, JournalEntrySummary } from "@/lib/types";

type EconomicIntent = components["schemas"]["EconomicIntent"];
type ReviewedDispositionPayload = components["schemas"]["ReviewedDispositionRequest"];

type ReviewedDispositionDraft = {
  transactionId: string;
  intent: EconomicIntent;
  counterAccountId: string;
  category: string;
  rationale: string;
  // Set when the row is divided over several accounts; the single-account fields above are then unused.
  parts: SplitPart[] | null;
};

const FLAGGED_STORAGE_KEY = "finance-unmatched-flagged";

const INTENT_OPTIONS: ReadonlyArray<{ value: EconomicIntent; label: string }> = [
  { value: "income", label: "Income" },
  { value: "expense", label: "Expense" },
  { value: "expense_refund", label: "Expense refund" },
  { value: "investment_purchase", label: "Investment purchase" },
  { value: "investment_sale", label: "Investment sale" },
  { value: "loan_principal", label: "Loan principal" },
  { value: "loan_interest", label: "Loan interest" },
  { value: "card_repayment", label: "Card repayment" },
  { value: "transfer", label: "Internal transfer" },
  { value: "unknown", label: "Unknown - needs review" },
];

// A transfer is paired, not posted, and an unknown type is not a decision.
const PART_INTENT_OPTIONS = INTENT_OPTIONS.filter((option) => !["transfer", "unknown"].includes(option.value));

export function compatibleAccountTypes(intent: EconomicIntent): Account["type"][] {
  switch (intent) {
    case "income": return ["INCOME"];
    case "expense":
    case "expense_refund":
    case "loan_interest": return ["EXPENSE"];
    case "investment_purchase":
    case "investment_sale":
    case "transfer": return ["ASSET"];
    case "loan_principal":
    case "card_repayment": return ["LIABILITY"];
    case "unknown": return [];
  }
}

const needsCategory = (intent: EconomicIntent): boolean =>
  ["income", "expense", "expense_refund", "loan_interest"].includes(intent);

export function isReviewedDispositionComplete(
  intent: EconomicIntent,
  counterAccountId: string,
  category: string,
  rationale: string,
): boolean {
  return Boolean(
    counterAccountId &&
    rationale.trim() &&
    intent !== "transfer" &&
    intent !== "unknown" &&
    (!needsCategory(intent) || category.trim()),
  );
}

function loadFlaggedFromStorage(): Set<string> {
  try {
    if (typeof window === "undefined") return new Set();
    const stored = localStorage.getItem(FLAGGED_STORAGE_KEY);
    if (stored) {
      const parsed = JSON.parse(stored);
      if (Array.isArray(parsed)) return new Set(parsed);
    }
  } catch (error) {
    console.warn("[UnmatchedBoard] Failed to load flagged state:", error);
  }
  return new Set();
}

function saveFlaggedToStorage(flagged: Set<string>): void {
  try {
    if (typeof window === "undefined") return;
    localStorage.setItem(FLAGGED_STORAGE_KEY, JSON.stringify([...flagged]));
  } catch (error) {
    console.warn("[UnmatchedBoard] Failed to save flagged state:", error);
  }
}

export default function UnmatchedBoard() {
  const searchParams = useSearchParams();
  const queryClient = useQueryClient();
  const statementId = searchParams.get("statement_id");
  const requestedReturnTo = searchParams.get("return_to");
  const statementReviewHref = statementId ? `/statements/${encodeURIComponent(statementId)}` : null;
  const safeReturnHref = statementReviewHref && requestedReturnTo === statementReviewHref ? requestedReturnTo : statementReviewHref;

  const [items, setItems] = useState<BankTransactionSummary[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [accountCreationType, setAccountCreationType] = useState<Account["type"] | null>(null);
  const [selected, setSelected] = useState<BankTransactionSummary | null>(null);
  const [draft, setDraft] = useState<ReviewedDispositionDraft | null>(null);
  const [posting, setPosting] = useState(false);
  const [postedEntry, setPostedEntry] = useState<JournalEntrySummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [flagged, setFlagged] = useState<Set<string>>(() => loadFlaggedFromStorage());
  const createdAccountsRef = useRef<Map<string, Account>>(new Map());
  const refreshSeqRef = useRef(0);

  const refresh = useCallback(async () => {
    const seq = ++refreshSeqRef.current;
    setLoaded(false);
    try {
      const [transactions, accountResponse] = await Promise.all([
        apiOperation("list_unmatched_reconciliation_unmatched_get", { query: { statement_id: statementId ?? undefined } }),
        apiOperation("list_accounts_accounts_get", { query: { is_active: true, limit: 500 } }),
      ]);
      if (seq !== refreshSeqRef.current) return;
      const serverIds = new Set(accountResponse.items.map((item) => item.id));
      for (const id of serverIds) {
        createdAccountsRef.current.delete(id);
      }
      const pendingCreated = Array.from(createdAccountsRef.current.values());
      setItems(transactions.items);
      setAccounts([...accountResponse.items, ...pendingCreated]);
      setError(null);
      setLoaded(true);
      setSelected((current) =>
        current && transactions.items.some((item) => item.id === current.id) ? current : (transactions.items[0] ?? null),
      );
    } catch (requestError) {
      if (seq !== refreshSeqRef.current) return;
      setLoaded(true);
      setError(requestError instanceof Error ? requestError.message : "Failed to load unmatched transactions.");
    }
  }, [statementId]);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    if (!selected) {
      setDraft(null);
      return;
    }
    setDraft((current) =>
      current?.transactionId === selected.id
        ? current
        : { transactionId: selected.id, intent: "unknown", counterAccountId: "", category: "", rationale: "", parts: null },
    );
    setPostedEntry(null);
  }, [selected]);

  const activeDraft = selected && draft?.transactionId === selected.id ? draft : null;

  const updateDraft = (changes: Partial<Omit<ReviewedDispositionDraft, "transactionId">>) => {
    setDraft((current) => (current && selected && current.transactionId === selected.id ? { ...current, ...changes } : current));
  };

  const currencyAccounts = useMemo(() => {
    if (!selected) return [];
    const currency = selected.currency || "SGD";
    return accounts.filter((a) => a.is_active && a.currency === currency);
  }, [accounts, selected]);

  const candidateAccounts = useMemo(() => {
    if (!selected) return [];
    const currency = selected.currency || "SGD";
    const types = activeDraft ? compatibleAccountTypes(activeDraft.intent) : [];
    return accounts.filter((a) => a.is_active && a.currency === currency && types.includes(a.type));
  }, [accounts, activeDraft, selected]);

  const toggleFlag = (transactionId: string) => {
    setFlagged((previous) => {
      const next = new Set(previous);
      if (next.has(transactionId)) next.delete(transactionId);
      else next.add(transactionId);
      saveFlaggedToStorage(next);
      return next;
    });
  };

  const removeFromList = (transactionId: string) => {
    setItems((previous) => previous.filter((item) => item.id !== transactionId));
    setSelected((current) => (current?.id === transactionId ? null : current));
  };

  const submitReviewedDisposition = async () => {
    if (!selected || !activeDraft || !canSubmit) return;
    const postedId = selected.id;
    setPosting(true);
    try {
      const rationale = activeDraft.rationale.trim();
      const payload: ReviewedDispositionPayload = activeDraft.parts
        ? {
            rationale,
            legs: activeDraft.parts.map((part) => ({
              account_id: part.accountId,
              intent: part.intent,
              amount: part.amount.trim(),
              ...(needsCategory(part.intent) ? { category: part.category.trim() } : {}),
            })),
          }
        : {
            intent: activeDraft.intent,
            counter_account_id: activeDraft.counterAccountId,
            rationale,
            ...(needsCategory(activeDraft.intent) ? { category: activeDraft.category.trim() } : {}),
          };
      const entry = await apiOperation(
        "submit_unmatched_reviewed_disposition_reconciliation_unmatched__txn_id__reviewed_dispositions_post",
        { path: { txn_id: postedId }, body: payload },
      );
      setError(null);
      await refresh();
      removeFromList(postedId);
      setPostedEntry(entry);
      void invalidateLedgerDerivedQueries(queryClient);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "Failed to save transaction review.");
    } finally {
      setPosting(false);
    }
  };

  const formatTxnAmount = (item: BankTransactionSummary) => formatCurrencyLocale(item.amount, item.currency || "SGD");
  const aiPrompt = useMemo(() => {
    if (!selected) return null;
    const { description, txn_date, amount, direction } = selected;
    return encodeURIComponent(
      `Help me interpret this transaction: ${description} on ${txn_date}, amount ${amount} (${direction === "IN" ? "inflow" : "outflow"}). Why might it be unmatched?`,
    );
  }, [selected]);
  const canSubmit =
    selected !== null &&
    activeDraft !== null &&
    (activeDraft.parts
      ? isSplitComplete(activeDraft.parts, String(selected.amount), activeDraft.rationale, needsCategory)
      : isReviewedDispositionComplete(activeDraft.intent, activeDraft.counterAccountId, activeDraft.category, activeDraft.rationale));

  return (
    <div className="min-w-0">
      <div className="page-header flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4 min-w-0">
        <div className="min-w-0">
          <h1 className="page-title">Unmatched Transactions</h1>
          <p className="page-description">Confirm the economic meaning before a source transaction can be posted.</p>
          <p className="mt-1 text-xs text-muted">Flags and hidden rows are local workspace triage only.</p>
        </div>
        <span className="badge badge-warning whitespace-nowrap shrink-0 self-start lg:self-auto">{items.length} unmatched · {flagged.size} flagged</span>
      </div>

      {error && <div className="mb-4 alert-error">{error}</div>}
      {loaded && statementId && items.length === 0 && !error && (
        <div className="mb-4 rounded-md border border-[var(--success)]/30 bg-[var(--success-muted)] p-4 text-sm">
          <p>All transactions for this statement are classified.</p>
          {safeReturnHref && <Link href={safeReturnHref} className="btn-primary mt-3 inline-flex">Return to statement review</Link>}
        </div>
      )}
      {postedEntry && (
        <div className="mb-4 p-3 rounded-md bg-[var(--success-muted)] border border-[var(--success)]/30 text-sm">
          Posted reviewed entry <strong>{postedEntry.id}</strong> on {postedEntry.entry_date}.
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-2 min-w-0">
        <div className="card p-5 min-w-0 overflow-hidden">
          <div className="flex flex-wrap justify-between items-center gap-2 mb-4 min-w-0">
            <h2 className="font-semibold">Unmatched List</h2>
            <span className="text-xs text-muted whitespace-nowrap shrink-0">{items.length} records</span>
          </div>
          <div className="space-y-2 max-h-[400px] overflow-y-auto min-w-0">
            {items.map((item) => (
              <button
                key={item.id}
                onClick={() => setSelected(item)}
                className={`w-full min-w-0 overflow-hidden text-left p-3 rounded-md transition-colors ${selected?.id === item.id ? "bg-[var(--accent-muted)] border border-[var(--accent)]" : "bg-[var(--background-muted)] hover:bg-[var(--background-muted)]/80"}`}
              >
                <div className="flex justify-between items-start gap-2 min-w-0">
                  <div className="min-w-0 flex-1 overflow-hidden">
                    <p className="font-medium text-sm truncate">{item.description}</p>
                    <p className="text-xs text-muted">{item.txn_date} · {item.direction === "IN" ? "In" : "Out"}</p>
                  </div>
                  <div className="text-right shrink-0">
                    <div className="font-semibold tabular-nums whitespace-nowrap text-[var(--accent)]">{formatTxnAmount(item)}</div>
                    {flagged.has(item.id) && <span className="badge badge-warning text-[10px] whitespace-nowrap">Flagged locally</span>}
                  </div>
                </div>
              </button>
            ))}
            {items.length === 0 && <div className="p-8 text-center text-muted text-sm">No unmatched transactions</div>}
          </div>
        </div>

        <div className="card p-5 min-w-0 overflow-hidden">
          <h2 className="font-semibold mb-4">Transaction Review</h2>
          {!selected || !activeDraft ? (
            <p className="text-sm text-muted">Select a transaction to review</p>
          ) : (
            <div className="space-y-4 min-w-0">
              <div className="p-3 rounded-md bg-[var(--background-muted)] min-w-0 overflow-hidden">
                <p className="font-medium truncate">{selected.description}</p>
                <p className="text-xs text-muted">{selected.txn_date} · {selected.direction === "IN" ? "Inflow" : "Outflow"}</p>
                <p className="text-xl font-semibold tabular-nums whitespace-nowrap text-[var(--accent)] mt-1">{formatTxnAmount(selected)}</p>
                {selected.reference && <p className="text-xs text-muted truncate">Ref: {selected.reference}</p>}
              </div>

              <button
                type="button"
                className="btn-secondary"
                onClick={() => updateDraft({ parts: activeDraft.parts ? null : [emptyPart(), emptyPart()] })}
              >
                {activeDraft.parts ? "Use one account" : "Split into parts"}
              </button>

              {activeDraft.parts ? (
                <SplitPartsFields
                  parts={activeDraft.parts}
                  total={String(selected.amount)}
                  currency={selected.currency || "SGD"}
                  accounts={currencyAccounts}
                  intentOptions={PART_INTENT_OPTIONS}
                  compatibleTypes={compatibleAccountTypes}
                  needsCategory={needsCategory}
                  onChange={(parts) => updateDraft({ parts })}
                  onCreateAccount={setAccountCreationType}
                />
              ) : (
                <>
                  <label className="block text-sm font-medium min-w-0">
                    Transaction type
                    <select
                      className="input mt-1 w-full"
                      value={activeDraft.intent}
                      onChange={(e) => updateDraft({ intent: e.target.value as EconomicIntent, counterAccountId: "" })}
                    >
                      {INTENT_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                      ))}
                    </select>
                  </label>

                  {activeDraft.intent === "transfer" ? (
                    <div className="rounded-md border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-3 text-sm">
                      Internal transfers must be paired in the reconciliation workbench; they cannot be posted as income or expense.
                    </div>
                  ) : activeDraft.intent === "unknown" ? (
                    <div className="rounded-md border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-3 text-sm">
                      Unknown transaction type must be resolved from source evidence before it can be posted.
                    </div>
                  ) : (
                    <>
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
                          <label htmlFor="counter-account-select" className="block text-sm font-medium">Counter account</label>
                          <button
                            type="button"
                            className="text-xs text-[var(--accent)] hover:underline whitespace-nowrap shrink-0"
                            onClick={() => setAccountCreationType(compatibleAccountTypes(activeDraft.intent)[0] || "EXPENSE")}
                          >
                            + Create counter account
                          </button>
                        </div>
                        <select
                          id="counter-account-select"
                          aria-label="Counter account"
                          className="input mt-1 w-full"
                          value={activeDraft.counterAccountId}
                          onChange={(e) => updateDraft({ counterAccountId: e.target.value })}
                        >
                          <option value="">Choose a compatible account</option>
                          {candidateAccounts.map((account) => (
                            <option key={account.id} value={account.id}>{account.name} · {account.type}</option>
                          ))}
                        </select>
                      </div>
                      {candidateAccounts.length === 0 && (
                        <div>
                          <p className="text-xs text-muted">
                            Create an active {compatibleAccountTypes(activeDraft.intent).join("/")} account in {selected.currency || "SGD"}, then select it here. Your review draft will be kept.
                          </p>
                          <button
                            type="button"
                            className="btn-secondary mt-2"
                            onClick={() => setAccountCreationType(compatibleAccountTypes(activeDraft.intent)[0])}
                          >
                            Create counter account
                          </button>
                        </div>
                      )}
                      {needsCategory(activeDraft.intent) && (
                        <label className="block text-sm font-medium">
                          Report category
                          <input
                            className="input mt-1 w-full"
                            value={activeDraft.category}
                            onChange={(e) => updateDraft({ category: e.target.value })}
                            maxLength={100}
                            placeholder="For example, DINING or SALARY"
                          />
                        </label>
                      )}
                    </>
                  )}
                </>
              )}

              {(activeDraft.parts || !["transfer", "unknown"].includes(activeDraft.intent)) && (
                <>
                  <label className="block text-sm font-medium">
                    Review rationale
                    <textarea
                      className="input mt-1 w-full min-h-20"
                      value={activeDraft.rationale}
                      onChange={(e) => updateDraft({ rationale: e.target.value })}
                      maxLength={500}
                      placeholder="What source evidence supports this decision?"
                    />
                  </label>
                  <button
                    type="button"
                    onClick={() => void submitReviewedDisposition()}
                    disabled={posting || !canSubmit}
                    className="btn-primary"
                  >
                    {posting ? "Posting reviewed entry..." : "Confirm and Post"}
                  </button>
                </>
              )}

              <div className="flex flex-wrap gap-2">
                {aiPrompt && <Link href={`/chat?prompt=${aiPrompt}`} className="btn-secondary">Ask AI</Link>}
                <button onClick={() => toggleFlag(selected.id)} className="btn-secondary">
                  {flagged.has(selected.id) ? "Unflag local" : "Flag local"}
                </button>
                <button onClick={() => removeFromList(selected.id)} className="btn-secondary">Hide locally</button>
              </div>
            </div>
          )}
        </div>
      </div>
      <AccountFormModal
        isOpen={accountCreationType !== null}
        initialType={accountCreationType ?? undefined}
        onClose={() => setAccountCreationType(null)}
        onSuccess={(account) => {
          createdAccountsRef.current.set(account.id, account);
          setAccounts((current) => [...current.filter((item) => item.id !== account.id), account]);
        }}
      />
    </div>
  );
}
