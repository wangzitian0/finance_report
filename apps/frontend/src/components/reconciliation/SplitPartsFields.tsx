"use client";

import { compareAmounts, formatAmount, subtractAmounts, sumAmounts } from "@/lib/audit/money";
import type { components } from "@/lib/api-types";
import type { Account } from "@/lib/types";

type EconomicIntent = components["schemas"]["EconomicIntent"];

export type SplitPart = {
  intent: EconomicIntent;
  accountId: string;
  amount: string;
  category: string;
};

export const emptyPart = (): SplitPart => ({ intent: "unknown", accountId: "", amount: "", category: "" });

// A positive amount with at most two decimal places; anything else is not yet an amount.
const AMOUNT = /^\d+(\.\d{1,2})?$/;
const amountOf = (part: SplitPart): string | null => {
  const text = part.amount.trim();
  return AMOUNT.test(text) && compareAmounts(text, 0) > 0 ? text : null;
};

export const leftToAllocate = (parts: SplitPart[], total: string): string =>
  formatAmount(subtractAmounts(total, sumAmounts(parts.map((part) => amountOf(part) ?? "0"))));

export function isSplitComplete(
  parts: SplitPart[],
  total: string,
  rationale: string,
  needsCategory: (intent: EconomicIntent) => boolean,
): boolean {
  return (
    Boolean(rationale.trim()) &&
    parts.length >= 2 &&
    parts.every(
      (part) =>
        part.accountId &&
        part.intent !== "unknown" &&
        amountOf(part) !== null &&
        (!needsCategory(part.intent) || part.category.trim()),
    ) &&
    compareAmounts(sumAmounts(parts.map((part) => amountOf(part) ?? "0")), total) === 0
  );
}

export default function SplitPartsFields({
  parts,
  total,
  currency,
  accounts,
  intentOptions,
  compatibleTypes,
  needsCategory,
  onChange,
  onCreateAccount,
}: {
  parts: SplitPart[];
  total: string;
  currency: string;
  accounts: Account[];
  intentOptions: ReadonlyArray<{ value: EconomicIntent; label: string }>;
  compatibleTypes: (intent: EconomicIntent) => Account["type"][];
  needsCategory: (intent: EconomicIntent) => boolean;
  onChange: (parts: SplitPart[]) => void;
  onCreateAccount: (type: Account["type"]) => void;
}) {
  const update = (index: number, changes: Partial<SplitPart>) =>
    onChange(parts.map((part, at) => (at === index ? { ...part, ...changes } : part)));

  return (
    <div className="space-y-3 min-w-0">
      {parts.map((part, index) => {
        const name = `Part ${index + 1}`;
        const types = compatibleTypes(part.intent);
        return (
          <fieldset key={index} className="space-y-2 rounded-md border border-[var(--border)] p-3 min-w-0">
            <legend className="px-1 text-sm font-medium">{name}</legend>
            <select
              aria-label={`${name} type`}
              className="input w-full"
              value={part.intent}
              onChange={(e) => update(index, { intent: e.target.value as EconomicIntent, accountId: "", category: "" })}
            >
              <option value="unknown">Choose a type</option>
              {intentOptions.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
            <select
              aria-label={`${name} account`}
              className="input w-full"
              value={part.accountId}
              onChange={(e) => update(index, { accountId: e.target.value })}
            >
              <option value="">Choose a compatible account</option>
              {accounts
                .filter((account) => types.includes(account.type))
                .map((account) => (
                  <option key={account.id} value={account.id}>{account.name} · {account.type}</option>
                ))}
            </select>
            {types.length > 0 && (
              <button
                type="button"
                className="text-xs text-[var(--accent)] hover:underline"
                onClick={() => onCreateAccount(types[0])}
              >
                + Create {types[0].toLowerCase()} account
              </button>
            )}
            <input
              aria-label={`${name} amount`}
              className="input w-full tabular-nums"
              inputMode="decimal"
              placeholder="0.00"
              value={part.amount}
              onChange={(e) => update(index, { amount: e.target.value })}
            />
            {needsCategory(part.intent) && (
              <input
                aria-label={`${name} report category`}
                className="input w-full"
                maxLength={100}
                placeholder="Report category"
                value={part.category}
                onChange={(e) => update(index, { category: e.target.value })}
              />
            )}
            {parts.length > 2 && (
              <button
                type="button"
                className="text-xs text-muted hover:underline"
                onClick={() => onChange(parts.filter((_, at) => at !== index))}
              >
                Remove {name.toLowerCase()}
              </button>
            )}
          </fieldset>
        );
      })}
      <div className="flex flex-wrap items-center justify-between gap-2">
        {parts.length < 10 && (
          <button type="button" className="btn-secondary" onClick={() => onChange([...parts, emptyPart()])}>
            Add part
          </button>
        )}
        <p className="text-sm tabular-nums" aria-live="polite">
          Left to allocate: {currency} {leftToAllocate(parts, total)}
        </p>
      </div>
    </div>
  );
}
