"use client";

import { useApiQuery } from "@/hooks/useApiQuery";
import { OPEN_POINTS_QUERY_KEY, SHARED_STALE_MS } from "@/lib/sharedQueries";

/** `GET /book/open`: the one list of open points. Home, the bell and /audit read it (#2646). */
export function useOpenPoints() {
  return useApiQuery(OPEN_POINTS_QUERY_KEY, "open_points_book_open_get", {}, { staleTime: SHARED_STALE_MS });
}
