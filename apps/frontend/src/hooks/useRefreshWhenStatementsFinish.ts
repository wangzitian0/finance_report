"use client";

import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useApiQueryAllPages } from "@/hooks/useApiQuery";
import { invalidateLedgerDerivedQueries } from "@/lib/queryClient";
import { SHARED_STALE_MS, STATEMENTS_LIST_QUERY_KEY } from "@/lib/sharedQueries";
import { PARSING_POLL_MS, statementInProgress } from "@/lib/statusLabels";

/**
 * A file is in the reports before the model has said what its payers are. The shell reads the statement list
 * again while a statement is in progress. When one is done, every page reads the figures of the books again.
 */
export function useRefreshWhenStatementsFinish(): void {
  const client = useQueryClient();
  const { data } = useApiQueryAllPages(STATEMENTS_LIST_QUERY_KEY, "list_statements_statements_get", {}, {
    staleTime: SHARED_STALE_MS,
    refetchInterval: (query) => (query.state.data?.items?.some(statementInProgress) ? PARSING_POLL_MS : false),
  });
  const inProgress = useRef<string[]>([]);
  useEffect(() => {
    const now = (data?.items ?? []).filter(statementInProgress).map((statement) => statement.id);
    const finished = inProgress.current.some((id) => !now.includes(id));
    inProgress.current = now;
    if (finished) void invalidateLedgerDerivedQueries(client);
  }, [data, client]);
}
