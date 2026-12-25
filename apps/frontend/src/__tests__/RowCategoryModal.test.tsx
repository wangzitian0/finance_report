import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { RowCategoryModal } from "@/components/statements/StatementReview";
import { ToastProvider } from "@/components/ui/Toast";
import { PENDING_CHAT_PROMPT_KEY } from "@/lib/advisor/chatStorage";
import { apiOperation } from "@/lib/api";
import { createAppQueryClient } from "@/lib/queryClient";
import type { BankStatementTransaction } from "@/lib/types";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/api", async (original) => ({ ...(await original<typeof import("@/lib/api")>()), apiOperation: vi.fn() }));

const CATEGORIES = [
  { code: "SALARY", label: "Salary", side: "IN", meaning: "Pay" },
  { code: "DINING", label: "Dining", side: "OUT", meaning: "Eating out" },
];
const TXN: BankStatementTransaction = {
  id: "txn-1", statement_id: "s1", txn_date: "2026-03-15", description: "STARBUCKS #998", amount: "5.50",
  direction: "OUT", currency: "SGD", to_confirm: false, created_at: "", updated_at: "",
};
const ROW = {
  id: "row-1", on: "2026-03-15", text: "STARBUCKS #998", money_in: false, amount: "5.50", currency: "SGD",
  balance_after: null, event_id: null, transfer_with: null, payer: "out STARBUCKS", category: "TO_CONFIRM",
  reason: "", by_person: false, single: false, to_confirm: true,
};
const onClose = vi.fn();
const onSuccess = vi.fn();
const show = (transaction: BankStatementTransaction | null, isOpen = true) => render(
  <QueryClientProvider client={createAppQueryClient()}>
    <ToastProvider>
      <RowCategoryModal isOpen={isOpen} onClose={onClose} onSuccess={onSuccess} statementId="s1" transaction={transaction} />
    </ToastProvider>
  </QueryClientProvider>,
);

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(apiOperation).mockImplementation(async (id) => (
    id === "list_rows_book_rows_get" ? { items: [ROW] }
      : id === "list_categories_book_categories_get" ? { items: CATEGORIES }
      : undefined
  ) as never);
});

describe("RowCategoryModal", () => {
  it("shows nothing while it is closed or has no row", () => {
    show(TXN, false);
    show(null);
    expect(screen.queryByText("Review Transaction")).toBeNull();
  });

  it("saves the answer about the payer of the row", async () => {
    show(TXN);

    expect(screen.getByText(/2026-03-15/)).toBeInTheDocument();
    const select = await screen.findByLabelText("Category of STARBUCKS #998");
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.change(select, { target: { value: "DINING" } });

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(apiOperation).toHaveBeenCalledWith("put_judgement_book_judgements_put", {
      body: { about: "out STARBUCKS", category: "DINING" },
    });
  });

  it("asks the assistant about the row", () => {
    show(TXN);

    fireEvent.click(screen.getByRole("button", { name: /Ask AI Assistant/ }));

    expect(sessionStorage.getItem(PENDING_CHAT_PROMPT_KEY)).toContain("STARBUCKS #998");
    expect(push).toHaveBeenCalledWith("/chat");
  });
});
