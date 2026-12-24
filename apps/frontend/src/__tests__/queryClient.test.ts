// @vitest-environment node
import { MutationObserver, type QueryClient, QueryObserver } from "@tanstack/react-query";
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
  it.each([
    ["a portfolio read", ["portfolio-holdings", false, ""], (client: QueryClient) => invalidatePortfolioQueries(client)],
    ["the account list", ["accounts"], (client: QueryClient) => client.invalidateQueries({ queryKey: ["accounts"] })],
  ])("restarts %s that is still loading when it is invalidated (#3467)", async (_name, key, invalidate) => {
    // A first read holds no data, so TanStack returns that same read on invalidation: the page
    // would keep a value that was read before the change.
    const client = createAppQueryClient();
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

    const invalidated = invalidate(client);
    await vi.waitFor(() => expect(reads).toBe(2));
    release[0]?.();
    release[1]?.();
    await invalidated;

    expect(client.getQueryData(key)).toBe("read after the change");
    unsubscribe();
  });
  it.each(["none", "inactive"] as const)("keeps a mounted first read running with refetchType %s", async (refetchType) => {
    const client = createAppQueryClient();
    const key = ["report-package", "framework"];
    let release: (answer: string) => void = () => {};
    const observer = new QueryObserver<string>(client, {
      queryKey: key,
      queryFn: () => new Promise<string>((resolve) => (release = resolve)),
    });
    const unsubscribe = observer.subscribe(() => {});

    await client.invalidateQueries({ queryKey: key, refetchType });
    release("first read");

    await vi.waitFor(() => expect(client.getQueryData(key)).toBe("first read"));
    unsubscribe();
  });
});
