"use client";

import Link from "next/link";
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";

import { Badge } from "@/components/ui";
import { useToast } from "@/components/ui/Toast";
import { useApiQuery } from "@/hooks/useApiQuery";
import { apiOperation } from "@/lib/api";
import type { Schemas } from "@/lib/api-schema";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { AskAiButton } from "@/components/statements/StatementView";
import { PAYERS_TO_CONFIRM_QUERY_KEY, PAYERS_TO_CONFIRM_REQUEST } from "@/lib/sharedQueries";

export type BookRow = Schemas["BookRowResponse"];
type Category = Schemas["Category"];

export const TO_CONFIRM_HREF = "/audit?tab=needs-you";
const TAKE_BACK = "take-back";

/** The rows of one file as the book knows them. Empty until the statement is in the books. */
export function useBookRows(statementId: string, enabled: boolean) {
  return useApiQuery(["book", "rows", statementId], "list_rows_book_rows_get", { query: { statement_id: statementId } }, {
    enabled,
    select: (data) => ({ items: data.items.filter((row) => row.event_id) }),
  });
}

/** Choose what the money was. The word of a person wins over the model, and the reports follow. */
export function CategorySelect({ about, name, moneyIn, category, byPerson, onSaved }: {
  about: string; name: string; moneyIn: boolean; category: Category; byPerson: boolean; onSaved?: () => void;
}) {
  const { showToast } = useToast();
  const categories = useApiQuery(["book-categories"], "list_categories_book_categories_get", {}, { staleTime: Infinity });
  const say = useMutation({
    mutationFn: (choice: string) => apiOperation("put_judgement_book_judgements_put", {
      body: { about, category: choice === TAKE_BACK ? null : (choice as Category) },
    }),
    onSuccess: () => {
      showToast("Saved. Your reports are up to date.", "success");
      onSaved?.();
    },
    onError: (err) => showToast(err instanceof Error ? err.message : "Failed to save the category", "error"),
  });
  const side = moneyIn ? "IN" : "OUT";
  const options = (categories.data?.items ?? []).filter((item) => item.side === side || item.side === "EITHER" || item.code === category);
  return (
    <select
      aria-label={`Category of ${name}`}
      className="input w-full py-1 text-xs"
      value={category}
      disabled={say.isPending || categories.isPending}
      onChange={(event) => say.mutate(event.target.value)}
    >
      <option value="TO_CONFIRM" disabled>To confirm</option>
      {options.map((item) => <option key={item.code} value={item.code} title={item.meaning}>{item.label}</option>)}
      {byPerson && <option value={TAKE_BACK}>Take my answer back</option>}
    </select>
  );
}

function Amount({ moneyIn, amount, currency }: { moneyIn: boolean; amount: string; currency: string }) {
  return (
    <span className={`whitespace-nowrap font-medium ${moneyIn ? "text-[var(--success)]" : "text-[var(--error)]"}`}>
      {moneyIn ? "+" : "-"}{formatCurrencyLocale(amount, currency)}
    </span>
  );
}

/** The rows of one file with what each was. What nobody knows comes first. */
export function BookRowTable({ rows }: { rows: BookRow[] }) {
  const [onlyThis, setOnlyThis] = useState(false);
  const unknown = rows.filter((row) => row.to_confirm);
  return (
    <section aria-label="Transactions" className="card flex h-full min-h-0 flex-col overflow-hidden">
      <div className="card-header flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium">Transactions</h3>
        <div className="flex flex-wrap items-center gap-3 text-xs">
          {unknown.length > 0 && <Link href={TO_CONFIRM_HREF} className="badge badge-warning">{unknown.length} to confirm · shown first</Link>}
          <label className="inline-flex items-center gap-1.5 text-muted">
            <input type="checkbox" checked={onlyThis} onChange={(event) => setOnlyThis(event.target.checked)} />
            Change one row only
          </label>
          <span className="text-muted">{rows.length} total</span>
        </div>
      </div>
      <ul className="min-h-0 flex-1 divide-y divide-[var(--border)] overflow-y-auto">
        {[...unknown, ...rows.filter((row) => !row.to_confirm)].map((row) => {
          const single = onlyThis || row.single || Boolean(row.transfer_with);
          return (
            <li key={row.id} className="grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-2 px-4 py-2 text-sm 2xl:grid-cols-[5.5rem_1fr_10rem_11rem]">
              <span className="text-muted">{row.on}</span>
              <span className="order-3 col-span-2 min-w-0 2xl:order-none 2xl:col-span-1">
                <span className="block break-words">{row.text}</span>
                {row.picture && <span className="block break-words text-xs text-muted">In the picture: {row.picture}</span>}
                {row.transfer_with && (
                  <Link href={`/statements/${row.transfer_with.statement_id}`} className="text-xs text-[var(--accent)] hover:underline">
                    Between your own accounts: {row.transfer_with.account}, {row.transfer_with.on}
                  </Link>
                )}
                {!row.transfer_with && row.by_person && <Badge variant="success">{row.single ? "You said, for this row" : "You said, for all from this payer"}</Badge>}
              </span>
              <span className="flex items-center justify-end gap-1">
                <Amount moneyIn={row.money_in} amount={row.amount} currency={row.currency} />
                <AskAiButton text={row.text} amount={row.amount} currency={row.currency} moneyIn={row.money_in} on={row.on} />
              </span>
              <span className="order-4 col-span-2 2xl:order-none 2xl:col-span-1">
                <CategorySelect
                  about={single ? `event ${row.event_id}` : row.payer}
                  name={row.text}
                  moneyIn={row.money_in}
                  category={row.category}
                  byPerson={row.by_person && row.single === single}
                />
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** The money that nobody knows the purpose of, one line for each payer, most money first. */
export function PayersToConfirm() {
  const { data } = useApiQuery(PAYERS_TO_CONFIRM_QUERY_KEY, "list_payers_book_payers_get", PAYERS_TO_CONFIRM_REQUEST);
  if (!data?.items.length) return null;
  return (
    <section id="payers" aria-label="What was this money?" className="card overflow-hidden">
      <div className="card-header">
        <h2 className="text-sm font-semibold">What was this money?</h2>
        <p className="text-xs text-muted">
          It is in your reports as &quot;To Confirm&quot;. Most money first. One answer covers every row of the payer.
        </p>
      </div>
      <ul className="divide-y divide-[var(--border)]">
        {data.items.map((of) => (
          <li key={`${of.payer} ${of.currency}`} className="grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-2 px-4 py-2 text-sm md:grid-cols-[1fr_8rem_11rem]">
            <span className="min-w-0">
              <span className="block break-words">{of.text}</span>
              <span className="text-xs text-muted">{of.times === 1 ? of.last : `${of.times} times, last on ${of.last}`}</span>
            </span>
            <span className="text-right"><Amount moneyIn={of.money_in} amount={of.amount} currency={of.currency} /></span>
            <span className="col-span-2 md:col-span-1">
              <CategorySelect about={of.payer} name={of.text} moneyIn={of.money_in} category={of.category} byPerson={of.by_person} />
            </span>
          </li>
        ))}
      </ul>
      {data.total > data.items.length && <p className="px-4 py-2 text-xs text-muted">{data.total - data.items.length} more payers with less money.</p>}
    </section>
  );
}
