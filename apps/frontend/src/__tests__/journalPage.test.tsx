import { act, render as R, screen as S, waitFor as W } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect as E, it, vi } from "vitest";
import JournalPage from "@/app/(main)/journal/page";
import { apiOperation } from "@/lib/api";
import * as X from "./helpers/shellTestFixtures";

const showToast = vi.fn();
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast }) }));
vi.mock("@/components/journal/JournalEntryForm", () => ({
  default: ({
    isOpen,
    onSuccess,
  }: {
    isOpen: boolean;
    onSuccess: () => void;
  }) => (isOpen ? <button onClick={onSuccess}>Mock Submit</button> : null),
}));
vi.mock("@/components/ui/ConfirmDialog", async () =>
  (await import("./helpers/shellTestFixtures")).confirmDlgMock(
    "Confirm",
    "Cancel",
    "void reason",
  ),
);
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);

describe("JournalPage", () => {
  beforeEach(() => {
    api.mockReset();
    showToast.mockReset();
    vi.stubGlobal(
      "confirm",
      vi.fn(() => true),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("retry, empty, create, details, filter", () =>
    X.runJournalEmptyAndDetails(api, () => R(<JournalPage />)));

  it("shows older entries below the ones on screen", async () => {
    const [first] = X.journalSampleRes().items;
    api
      .mockResolvedValueOnce({ items: [{ ...first, id: "a", memo: "March" }], total: 2 })
      .mockResolvedValueOnce({ items: [{ ...first, id: "b", memo: "January" }], total: 2 });
    R(<JournalPage />);
    await S.findByText("March");
    X.clkBtn("Show older entries (1 more)");
    await S.findByText("January");
    E(S.getByText("March")).toBeInTheDocument();
    E(api.mock.calls[1][1]).toEqual({ query: { status_filter: undefined, offset: 1 } });
    E(S.queryByRole("button", { name: /older/ })).toBeNull();
  });

  it("an answer for the filter before does not replace the list of the chosen filter", async () => {
    const [first] = X.journalSampleRes().items;
    let late: (value: unknown) => void = () => undefined;
    api
      .mockReturnValueOnce(new Promise((resolve) => { late = resolve; }) as never)
      .mockResolvedValueOnce({ items: [{ ...first, memo: "Voided rent" }], total: 1 });
    R(<JournalPage />);
    X.clkBtn("void");
    await S.findByText("Voided rent");
    await act(async () => late({ items: [{ ...first, memo: "Salary" }], total: 1 }));
    E(S.getByText("Voided rent")).toBeInTheDocument();
    E(S.queryByText("Salary")).toBeNull();
  });

  it("post/delete/void & cancel", async () => {
    const res = X.journalSampleRes();
    api
      .mockResolvedValueOnce(res)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(res)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(res)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce({ items: [] });
    const v1 = R(<JournalPage />);
    await X.runJournalCrudActions(api);
    v1.unmount();

    api.mockResolvedValueOnce(res);
    R(<JournalPage />);
    await S.findByText("Draft Entry");
    for (const [b, c] of [
      ["Delete", "Delete Entry"],
      ["Void", "Void Entry"],
    ] as const) {
      X.clkBtn(b);
      X.clkBtn("Cancel");
      await W(() => E(S.queryByRole("button", { name: c })).toBeNull());
    }
  });

  it.each([
    ["Post", null, "post denied"],
    ["Delete", "Delete Entry", "delete denied"],
    ["Void", "Void Entry", "void denied"],
  ] as const)("error %s", async (a, c, msg) => {
    api
      .mockResolvedValueOnce(X.journalSampleRes())
      .mockRejectedValueOnce(new Error(msg));
    R(<JournalPage />);
    await S.findByText("Draft Entry");
    X.clkBtn(a);
    if (c) X.clkBtn(c);
    await W(() => E(S.getAllByText(msg).length).toBeGreaterThan(0));
    // Loading worked, so the list stays: only the action failed.
    E(S.getByText("Draft Entry")).toBeTruthy();
    E(S.queryByText("Failed to load entries")).toBeNull();
  });
});
