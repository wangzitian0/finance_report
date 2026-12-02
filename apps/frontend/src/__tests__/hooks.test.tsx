import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useBodyScrollLock, useFocusTrap } from "@/components/ui/Overlay";
import { useApiQuery } from "@/hooks/useApiQuery";
import { useBaseCurrency } from "@/hooks/useBaseCurrency";
import { useCurrencies } from "@/hooks/useCurrencies";
import { apiOperation } from "@/lib/api";

vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);
const op = "list_accounts_accounts_get" as const;
const E = expect;

describe("useApiQuery", () => {
  beforeEach(() => {
    api.mockReset();
  });

  it("AC-testing.fe-async.1 useApiQuery", async () => {
    api.mockResolvedValueOnce({ items: [], total: 0 });
    const q1 = renderHook(() => useApiQuery(["ex"], op, {}));
    await waitFor(() => E(q1.result.current.isSuccess).toBe(true));
    E(q1.result.current.data).toEqual({ items: [], total: 0 });
    E(api).toHaveBeenCalledWith(op, {});
    api.mockRejectedValueOnce(new Error("500"));
    const q2 = renderHook(() => useApiQuery(["fail"], op, {}));
    await waitFor(() => E(q2.result.current.isError).toBe(true));
    E([q2.result.current.error?.message, q2.result.current.data]).toEqual([
      "500",
      undefined,
    ]);
    const q3 = renderHook(() =>
      useApiQuery(["dis"], op, {}, { enabled: false }),
    );
    await waitFor(() => E(q3.result.current.fetchStatus).toBe("idle"));
    E([q3.result.current.isPending, api.mock.calls.length]).toEqual([true, 2]);
    api.mockResolvedValueOnce({ items: [], total: 3 });
    const q4 = renderHook(() =>
      useApiQuery(["sel"], op, {}, { select: (d) => d.total }),
    );
    await waitFor(() => E(q4.result.current.isSuccess).toBe(true));
    E(q4.result.current.data).toBe(3);
    api.mockReset();
    api.mockResolvedValue({ items: [], total: 42 });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 60_000 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const a = renderHook(() => useApiQuery(["s", "k"], op, {}), { wrapper });
    await waitFor(() => E(a.result.current.isSuccess).toBe(true));
    const b = renderHook(() => useApiQuery(["s", "k"], op, {}), { wrapper });
    await waitFor(() => E(b.result.current.isSuccess).toBe(true));
    E([b.result.current.data, api.mock.calls.length]).toEqual([
      { items: [], total: 42 },
      1,
    ]);
    const c = renderHook(() => useApiQuery(["s", "o"], op, {}), { wrapper });
    await waitFor(() => E(c.result.current.isSuccess).toBe(true));
    E(api).toHaveBeenCalledTimes(2);
  });
});

describe("useBaseCurrency (#1487)", () => {
  beforeEach(() => {
    api.mockReset();
  });

  it("defaults to SGD while loading", () => {
    api.mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useBaseCurrency());
    expect(result.current.loading).toBe(true);
    expect(result.current.baseCurrency).toBe("SGD");
  });
  it("returns the configured base currency from app config", async () => {
    api.mockResolvedValue({ base_currency: "HKD" } as never);
    const { result } = renderHook(() => useBaseCurrency());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.baseCurrency).toBe("HKD");
  });
  it("falls back to SGD on API error", async () => {
    api.mockRejectedValue(new Error("network error"));
    const { result } = renderHook(() => useBaseCurrency());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.baseCurrency).toBe("SGD");
  });
});

describe("useCurrencies", () => {
  beforeEach(() => {
    api.mockReset();
  });

  it("AC16.9.1 returns default currencies while loading", () => {
    api.mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useCurrencies());
    expect(result.current.loading).toBe(true);
    expect(result.current.currencies).toEqual(["SGD", "USD", "EUR"]);
  });
  it("AC16.9.2 updates currencies from API response", async () => {
    api.mockResolvedValue(["SGD", "USD", "EUR", "GBP"] as never);
    const { result } = renderHook(() => useCurrencies());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.currencies).toEqual(["SGD", "USD", "EUR", "GBP"]);
  });
  it("AC16.9.3 falls back to defaults when API returns empty array", async () => {
    api.mockResolvedValue([] as never);
    const { result } = renderHook(() => useCurrencies());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.currencies).toEqual(["SGD", "USD", "EUR"]);
  });
  it("AC16.9.3 falls back to defaults on API error", async () => {
    api.mockRejectedValue(new Error("network error"));
    const { result } = renderHook(() => useCurrencies());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.currencies).toEqual(["SGD", "USD", "EUR"]);
  });
}); // AC-pricing.fe-currencies.1 AC-pricing.fe-currencies.2 AC-pricing.fe-currencies.3

describe("useBodyScrollLock (#1608)", () => {
  afterEach(() => {
    document.body.style.overflow = "";
    document.body.style.paddingRight = "";
  });

  it("locks body scroll while open and restores on close", () => {
    const { rerender, unmount } = renderHook(
      ({ open }) => useBodyScrollLock(open),
      { initialProps: { open: false } },
    );
    expect(document.body.style.overflow).toBe("");
    rerender({ open: true });
    expect(document.body.style.overflow).toBe("hidden");
    rerender({ open: false });
    expect(document.body.style.overflow).toBe("");
    unmount();
  });
  it("compensates for the scrollbar width so desktop content does not shift", () => {
    Object.defineProperty(window, "innerWidth", {
      value: 1024,
      configurable: true,
    });
    Object.defineProperty(document.documentElement, "clientWidth", {
      value: 1009,
      configurable: true,
    });
    const { unmount } = renderHook(() => useBodyScrollLock(true));
    expect(document.body.style.paddingRight).toBe("15px");
    unmount();
    expect(document.body.style.paddingRight).toBe("");
  });
  it("stays locked until the last of two overlapping locks releases", () => {
    const a = renderHook(() => useBodyScrollLock(true));
    const b = renderHook(() => useBodyScrollLock(true));
    expect(document.body.style.overflow).toBe("hidden");
    a.unmount();
    expect(document.body.style.overflow).toBe("hidden");
    b.unmount();
    expect(document.body.style.overflow).toBe("");
  });
});

describe("useFocusTrap", () => {
  it("returns early when container is not present", () => {
    const ref = { current: null } as never;
    const { result } = renderHook(() => useFocusTrap(ref, true));
    expect(result).toBeDefined();
  });
  it("wraps Tab to first element when on last element without shift", () => {
    const container = document.createElement("div");
    const btn1 = document.createElement("button");
    const btn2 = document.createElement("button");
    container.appendChild(btn1);
    container.appendChild(btn2);
    document.body.appendChild(container);
    const ref = { current: container } as never;
    renderHook(() => useFocusTrap(ref, true));
    btn2.focus();
    const ev = new KeyboardEvent("keydown", { key: "Tab", bubbles: true });
    Object.defineProperty(ev, "shiftKey", { get: () => false });
    act(() => container.dispatchEvent(ev));
    expect(document.activeElement).toBe(btn1);
    container.remove();
  });
});
