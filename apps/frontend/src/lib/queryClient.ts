import { MutationCache, type Query, QueryClient, type QueryKey } from "@tanstack/react-query";

import { SHARED_STALE_MS } from "@/lib/sharedQueries";

/**
 * Query-key prefixes that hold data derived from the ledger (#2583 S4).
 *
 * Home, /audit and the report pages keep these reads in the cache for `SHARED_STALE_MS`.
 * A successful mutation can change them, so `createAppQueryClient` marks them stale after every
 * successful mutation. Active queries refetch at once. Inactive queries refetch on the next mount.
 */
export const LEDGER_DERIVED_QUERY_KEYS: readonly QueryKey[] = [
  ["statements"],
  ["reconciliation"],
  ["accounts"],
  ["dashboard"],
  ["report"],
  ["reports"],
  ["report-package"],
  ["reports-net-worth-allocation"],
  ["workflow"],
  ["ai", "suggestions"],
  ["statement-review"],
  ["pending-statements"],
  ["statement-conflicts"],
  ["statement-review-custody-accounts"],
  ["journal-entries"],
  // The advisor brief reads the report readiness, so a ledger change can outdate it.
  ["chat", "suggestions"],
];

/**
 * The first key elements of the `/portfolio` reads that are not ledger-derived prefixes (#2648). The
 * page also reads `["reports-net-worth-allocation", ...]`: neither `portfolio-` nor `["report"]` covers it.
 */
const PORTFOLIO_READ_HEADS = ["reports-net-worth-allocation"] as const;

/** True for a read of `/portfolio`: its key starts with a "portfolio-" element or a listed head. */
function isPortfolioQueryKey(queryKey: QueryKey): boolean {
  const head = queryKey[0];
  return (
    typeof head === "string" &&
    (head.startsWith("portfolio-") || (PORTFOLIO_READ_HEADS as readonly string[]).includes(head))
  );
}

/**
 * Mark the reads of `/portfolio` stale, for example `["portfolio-holdings", ...]`,
 * `["portfolio-summary", ...]` and `["reports-net-worth-allocation", ...]` (#2648). A successful
 * brokerage import changes them. They are not ledger-derived prefixes: each read has its own first
 * key element.
 */
export async function invalidatePortfolioQueries(client: QueryClient): Promise<void> {
  const portfolioReads = { predicate: (query: Query) => isPortfolioQueryKey(query.queryKey) };
  // A read that is still loading for the first time holds no data. `invalidateQueries` would
  // return that same read instead of restarting it, and the page would keep a value that was
  // read before the change (#3467). Cancel it first, so that the refetch reads after the change.
  await client.cancelQueries(portfolioReads);
  await client.invalidateQueries(portfolioReads);
}

export function invalidateLedgerDerivedQueries(client: QueryClient): Promise<unknown> {
  return Promise.all(
    LEDGER_DERIVED_QUERY_KEYS.map((queryKey) => client.invalidateQueries({ queryKey })),
  );
}

export function createAppQueryClient(): QueryClient {
  const client: QueryClient = new QueryClient({
    mutationCache: new MutationCache({
      onSuccess: () => {
        void invalidateLedgerDerivedQueries(client);
      },
    }),
    defaultOptions: {
      queries: {
        staleTime: SHARED_STALE_MS,
        retry: 1,
        refetchOnWindowFocus: false,
      },
    },
  });
  return client;
}
