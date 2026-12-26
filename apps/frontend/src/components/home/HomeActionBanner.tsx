"use client";

import Link from "next/link";
import { ArrowRight, ShieldCheck } from "lucide-react";

import { openPointsTitle } from "@/components/OpenPoints";
import { useApiQueryAllPages } from "@/hooks/useApiQuery";
import { useOpenPoints } from "@/hooks/useOpenPoints";
import { NEEDS_YOU_HREF, withAttentionSource } from "@/lib/attentionNavigation";
import { SHARED_STALE_MS, STATEMENTS_LIST_QUERY_KEY } from "@/lib/sharedQueries";

/**
 * The one banner of Home (#2621 LC, #2646): the number of open points and the first one, with a
 * link to Needs you. With nothing open and no file yet, it asks for the first statement.
 */
export function HomeActionBanner() {
  const open = useOpenPoints().data;
  const statements = useApiQueryAllPages(STATEMENTS_LIST_QUERY_KEY, "list_statements_statements_get", {}, { staleTime: SHARED_STALE_MS }).data;
  if (!open) return null;
  const first = open.items[0];
  if (!first && statements?.items.length !== 0) return null;

  return (
    <section aria-label="Needs attention" className="card flex flex-col gap-2 border-[var(--warning)]/50 p-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex min-w-0 items-start gap-2">
        <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warning)]" aria-hidden="true" />
        <div className="min-w-0">
          <h2 className="text-sm font-semibold">{first ? openPointsTitle(open.total) : "Upload your first statement"}</h2>
          {first ? (
            <p className="text-xs text-muted">
              <span>First: </span>
              <Link href={withAttentionSource(first.href)} className="font-medium text-[var(--foreground)] hover:underline">
                {first.says}
              </Link>
            </p>
          ) : (
            <p className="text-xs text-muted">The three statements fill in once a bank statement that you upload is read.</p>
          )}
        </div>
      </div>
      <Link href={first ? NEEDS_YOU_HREF : "/upload"} className="btn-primary inline-flex shrink-0 items-center gap-1 px-3 py-1.5 text-xs">
        {first ? "Open Needs you" : "Upload statements"}
        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
      </Link>
    </section>
  );
}
