// @vitest-environment node
import { MutationObserver, QueryObserver } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import {
  LEDGER_DERIVED_QUERY_KEYS,
  createAppQueryClient,
  invalidatePortfolioQueries,
} from "@/lib/queryClient";
const PROBE = "__probe__";
describe("app query client (#2583 S4)", () => {
  it("marks every ledger-derived read stale after a successful mutation", async () => {
    const client = createAppQueryClient();
    const seeded = LEDGER_DERIVED_QUERY_KEYS.map((key) => [...key, PROBE]);
    expect(seeded.length).toBeGreaterThanOrEqual(8);
    for (const key of seeded) client.setQueryData(key, { probe: true });
    const unrelated = ["settings", "profile", PROBE];
    client.setQueryData(unrelated, { probe: true });
    await new MutationObserver(client, {
      mutationFn: async () => "ok",
    }).mutate();
    for (const key of seeded) {
      expect(
        client.getQueryState(key)?.isInvalidated,
        `${JSON.stringify(key)} stayed fresh`,
      ).toBe(true);
    }
    expect(client.getQueryState(unrelated)?.isInvalidated).toBe(false);
  });
  it("keeps the cache after a failed mutation", async () => {
    const client = createAppQueryClient();
    const key = ["report", "balance-sheet", PROBE];
    client.setQueryData(key, { probe: true });
    await expect(
      new MutationObserver(client, {
        mutationFn: async () => {
          throw new Error("rejected");
        },
      }).mutate(),
    ).rejects.toThrow("rejected");
    expect(client.getQueryState(key)?.isInvalidated).toBe(false);
  });
  it("invalidation covers the keys that the Home, Attention and report routes use", () => {
    const prefixes = LEDGER_DERIVED_QUERY_KEYS.map((key) => key[0]);
    expect(prefixes).toEqual(
      expect.arrayContaining([
        "statements",
        "reconciliation",
        "accounts",
        "dashboard",
        "report",
        "reports",
        "report-package",
        "reports-net-worth-allocation",
        "workflow",
        "chat",
        "ai",
        "statement-review",
        "pending-statements",
        "statement-conflicts",
        "statement-review-custody-accounts",
        "journal-entries",
      ]),
    );
  });
  it("restarts a portfolio read that is still loading when the portfolio is invalidated (#3467)", async () => {
    // A first read holds no data, so `invalidateQueries` alone returns that same read: the page
    // would keep a value that was read before the change.
    const client = createAppQueryClient();
    const key = ["portfolio-holdings", false, ""];
    const answers = ["read before the change", "read after the change"];
    const release: Array<() => void> = [];
    let reads = 0;
    const observer = new QueryObserver<string>(client, {
      queryKey: key,
      queryFn: () => {
        const answer = answers[reads++];
        return new Promise<string>((resolve) => release.push(() => resolve(answer)));
      },
    });
    const unsubscribe = observer.subscribe(() => {});
    expect(reads).toBe(1);
    expect(client.getQueryData(key)).toBeUndefined();

    const invalidated = invalidatePortfolioQueries(client);
    await vi.waitFor(() => expect(reads).toBe(2));
    release[0]?.();
    release[1]?.();
    await invalidated;

    expect(client.getQueryData(key)).toBe("read after the change");
    unsubscribe();
  });
});
