"use client";

import { useMemo } from "react";

import { useApiQuery, useApiQueryAllPages } from "@/hooks/useApiQuery";
import { buildAttentionItems, type AttentionItem } from "@/lib/workflow/attention";
import {
  PAYERS_TO_CONFIRM_QUERY_KEY,
  PAYERS_TO_CONFIRM_REQUEST,
  PROCESSING_PENDING_QUERY_KEY,
  SHARED_STALE_MS,
  STATEMENTS_LIST_QUERY_KEY,
} from "@/lib/sharedQueries";

export interface AttentionQueue {
  /** The queue, lowest confidence first. Null until each source settles. */
  items: AttentionItem[] | null;
  /** True when a source failed. The items then hold only the sources that loaded. */
  failed: boolean;
  /** The message of a failed source. Null while a failed source fetches again. */
  error: string | null;
  /** Fetch the failed sources again. */
  retry: () => void;
}

/**
 * The confidence queue of the items that need the user (#2646).
 *
 * Home, the `/audit` tabs and the Needs Confirmation list read this one hook, so they show the
 * same count and the same first item. The sources use the shared query keys (#2583 S4).
 */
export function useAttentionQueue(): AttentionQueue {
  const statements = useApiQueryAllPages(STATEMENTS_LIST_QUERY_KEY, "list_statements_statements_get", {}, { staleTime: SHARED_STALE_MS });
  const payers = useApiQuery(PAYERS_TO_CONFIRM_QUERY_KEY, "list_payers_book_payers_get", PAYERS_TO_CONFIRM_REQUEST, { staleTime: SHARED_STALE_MS });
  const processing = useApiQueryAllPages(
    PROCESSING_PENDING_QUERY_KEY,
    "list_processing_pending_reconciliation_transfers_pending_get",
    {},
    { staleTime: SHARED_STALE_MS },
  );
  const sources = [statements, payers, processing];
  const failedSource = sources.find((source) => source.isError);
  const retrying = sources.some((source) => source.isError && source.isFetching);
  const settled = sources.every((source) => source.isSuccess || source.isError);

  const statementItems = statements.data?.items;
  const payersData = payers.data;
  const processingItems = processing.data?.items;
  const items = useMemo(
    () =>
      settled
        ? buildAttentionItems({
            statements: statementItems ?? [],
            payers: payersData ?? null,
            processing: processingItems ?? [],
          })
        : null,
    [settled, statementItems, payersData, processingItems],
  );

  return {
    items,
    failed: Boolean(failedSource),
    error:
      failedSource && !retrying ? (failedSource.error?.message ?? "Failed to load items that need confirmation") : null,
    retry: () => {
      for (const source of sources) if (source.isError) void source.refetch();
    },
  };
}
