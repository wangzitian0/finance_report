import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import JournalPage from "@/app/(main)/journal/page";
import { apiOperation } from "@/lib/api";

vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));

const entry = (status: string) => ({
  id: "e1",
  memo: "Card spend",
  entry_date: "2026-01-01",
  status,
  source_type: "auto_matched",
  created_at: "2026-01-01T00:00:00Z",
  lines: [
    { id: "l1", account_id: "a1", direction: "DEBIT", amount: "30.00", currency: "SGD" },
    { id: "l2", account_id: "a2", direction: "CREDIT", amount: "30.00", currency: "SGD" },
  ],
});

describe("JournalPage void dialog", () => {
  it.each([
    ["reconciled", true],
    ["posted", false],
  ])("for a %s entry tells that a matched transaction goes back to unmatched: %s", async (status, warns) => {
    vi.mocked(apiOperation).mockResolvedValue({ items: [entry(status)] });
    render(<JournalPage />);
    await screen.findByText("Card spend");
    fireEvent.click(screen.getByRole("button", { name: "Void" }));

    expect(screen.getByRole("dialog")).toHaveTextContent("A reversal entry will be created automatically.");
    expect(screen.queryByText(/go back to unmatched/) !== null).toBe(warns);
  });

  it("offers no Void on a reversal entry", async () => {
    vi.mocked(apiOperation).mockResolvedValue({ items: [{ ...entry("posted"), is_reversal: true }] });
    render(<JournalPage />);
    await screen.findByText("Card spend");

    expect(screen.queryByRole("button", { name: "Void" })).toBeNull();
  });
});
