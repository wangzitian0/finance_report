"use client";

import { useEffect, useState } from "react";

import { DetailDialog } from "@/components/ui/Overlay";
import { apiOperation } from "@/lib/api";
import type { Account } from "@/lib/types";

export interface ReconciliationAdjustmentPayload {
  account_id: string;
  bank_balance: string;
  book_balance: string;
  threshold: string;
  fx_rate?: string | null;
  entry_date?: string | null;
}

export function ReconciliationAdjustmentPanel({
  open,
  onClose,
  onSubmitAdjustment,
  onSuccess,
}: {
  open: boolean;
  onClose: () => void;
  onSubmitAdjustment?: (payload: ReconciliationAdjustmentPayload) => Promise<unknown>;
  onSuccess?: () => void;
}) {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [accountId, setAccountId] = useState("");
  const [bankBalance, setBankBalance] = useState("");
  const [bookBalance, setBookBalance] = useState("");
  const [threshold, setThreshold] = useState("0.05");
  const [fxRate, setFxRate] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    apiOperation("list_accounts_accounts_get", { query: { is_active: true } })
      .then((res) => {
        if (cancelled) return;
        const items = res.items ?? [];
        setAccounts(items);
        if (items.length > 0) {
          setAccountId((prev) => prev || items[0].id);
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Failed to load accounts");
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  if (!open) return null;

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!accountId) {
      setError("Select an account first");
      return;
    }
    if (!bankBalance.trim() || !bookBalance.trim()) {
      setError("Enter both bank balance and book balance");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const payload: ReconciliationAdjustmentPayload = {
        account_id: accountId,
        bank_balance: bankBalance.trim(),
        book_balance: bookBalance.trim(),
        threshold: threshold.trim() || "0.05",
        ...(fxRate.trim() ? { fx_rate: fxRate.trim() } : {}),
      };
      if (onSubmitAdjustment) {
        await onSubmitAdjustment(payload);
      } else {
        await apiOperation("post_reconciliation_adjustment_reconciliation_adjustments_post", { body: payload });
      }
      setBankBalance("");
      setBookBalance("");
      setFxRate("");
      onSuccess?.();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to post adjustment");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <DetailDialog isOpen onClose={onClose} title="Micro-Delta Rounding Adjustment">
      <form onSubmit={handleSubmit} className="space-y-4" data-testid="reconciliation-adjustment-form">
        <p className="text-xs text-muted">
          Write off immaterial reconciliation discrepancies (|delta| ≤ threshold) to BankRoundingDifference.
        </p>
        <div className="grid gap-1">
          <label htmlFor="adjustment-account-select" className="text-xs font-medium text-muted">Account</label>
          <select
            id="adjustment-account-select"
            data-testid="adjustment-account-select"
            className="input"
            value={accountId}
            onChange={(e) => setAccountId(e.target.value)}
          >
            {accounts.length === 0 ? (
              <option value="">Loading accounts…</option>
            ) : (
              accounts.map((acc) => (
                <option key={acc.id} value={acc.id}>
                  {acc.name} ({acc.currency})
                </option>
              ))
            )}
          </select>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="grid gap-1">
            <label htmlFor="adjustment-bank-balance" className="text-xs font-medium text-muted">Bank balance</label>
            <input
              id="adjustment-bank-balance"
              data-testid="adjustment-bank-balance"
              className="input"
              inputMode="decimal"
              value={bankBalance}
              onChange={(e) => setBankBalance(e.target.value)}
              placeholder="100.02"
            />
          </div>
          <div className="grid gap-1">
            <label htmlFor="adjustment-book-balance" className="text-xs font-medium text-muted">Book balance</label>
            <input
              id="adjustment-book-balance"
              data-testid="adjustment-book-balance"
              className="input"
              inputMode="decimal"
              value={bookBalance}
              onChange={(e) => setBookBalance(e.target.value)}
              placeholder="100.00"
            />
          </div>
          <div className="grid gap-1">
            <label htmlFor="adjustment-threshold" className="text-xs font-medium text-muted">Threshold</label>
            <input
              id="adjustment-threshold"
              data-testid="adjustment-threshold"
              className="input"
              inputMode="decimal"
              value={threshold}
              onChange={(e) => setThreshold(e.target.value)}
            />
          </div>
          <div className="grid gap-1">
            <label htmlFor="adjustment-fx-rate" className="text-xs font-medium text-muted">FX rate (non-base)</label>
            <input
              id="adjustment-fx-rate"
              data-testid="adjustment-fx-rate"
              className="input"
              inputMode="decimal"
              value={fxRate}
              onChange={(e) => setFxRate(e.target.value)}
              placeholder="1.35 (optional)"
            />
          </div>
        </div>

        {error && <div className="alert-error" role="alert">{error}</div>}

        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="btn-secondary">Cancel</button>
          <button type="submit" disabled={submitting} className="btn-primary" data-testid="submit-reconciliation-adjustment">
            {submitting ? "Posting..." : "Post Adjustment"}
          </button>
        </div>
      </form>
    </DetailDialog>
  );
}
