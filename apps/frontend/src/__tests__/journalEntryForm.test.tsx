import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import JournalEntryForm from "@/components/journal/JournalEntryForm";
import { apiOperation } from "@/lib/api";

vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);

describe("JournalEntryForm (UC-24 unmocked payroll split)", () => {
  beforeEach(() => {
    api.mockReset();
  });

  it("submits balanced 4-line payroll gross-to-net + tax + CPF split", async () => {
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    api.mockImplementation(async (op: string) => {
      if (op === "list_accounts_accounts_get") {
        return {
          items: [
            { id: "acc-bank", name: "DBS Cash", code: "1001", type: "ASSET", currency: "SGD", is_active: true },
            { id: "acc-salary", name: "Salary Income", code: "4001", type: "INCOME", currency: "SGD", is_active: true },
            { id: "acc-tax", name: "Income Tax", code: "5101", type: "EXPENSE", currency: "SGD", is_active: true },
            { id: "acc-cpf", name: "Employee CPF", code: "1201", type: "ASSET", currency: "SGD", is_active: true },
          ],
          total: 4,
        };
      }
      if (op === "create_entry_journal_entries_post") {
        return { id: "je-payroll-1", status: "draft", lines: [] };
      }
      return {};
    });

    render(<JournalEntryForm isOpen onClose={onClose} onSuccess={onSuccess} />);

    await screen.findAllByText("1001 - DBS Cash");
    fireEvent.change(screen.getByPlaceholderText("Description"), { target: { value: "May Payroll Split" } });
    fireEvent.click(screen.getByRole("button", { name: "+ Add Line" }));
    fireEvent.click(screen.getByRole("button", { name: "+ Add Line" }));

    fireEvent.change(screen.getByLabelText("Line 1 account"), { target: { value: "acc-bank" } });
    fireEvent.change(screen.getByLabelText("Line 1 direction"), { target: { value: "DEBIT" } });
    fireEvent.change(screen.getByLabelText("Line 1 amount"), { target: { value: "4000.00" } });

    fireEvent.change(screen.getByLabelText("Line 2 account"), { target: { value: "acc-salary" } });
    fireEvent.change(screen.getByLabelText("Line 2 direction"), { target: { value: "CREDIT" } });
    fireEvent.change(screen.getByLabelText("Line 2 amount"), { target: { value: "5000.00" } });

    fireEvent.change(screen.getByLabelText("Line 3 account"), { target: { value: "acc-tax" } });
    fireEvent.change(screen.getByLabelText("Line 3 direction"), { target: { value: "DEBIT" } });
    fireEvent.change(screen.getByLabelText("Line 3 amount"), { target: { value: "400.00" } });

    fireEvent.change(screen.getByLabelText("Line 4 account"), { target: { value: "acc-cpf" } });
    fireEvent.change(screen.getByLabelText("Line 4 direction"), { target: { value: "DEBIT" } });
    fireEvent.change(screen.getByLabelText("Line 4 amount"), { target: { value: "600.00" } });

    await screen.findByText("✓ Balanced in SGD");
    const submitBtn = screen.getByRole("button", { name: "Create Draft" });
    fireEvent.submit(submitBtn.closest("form")!);

    await waitFor(() => {
      expect(api).toHaveBeenCalledWith(
        "create_entry_journal_entries_post",
        expect.objectContaining({
          body: expect.objectContaining({
            memo: "May Payroll Split",
            lines: expect.arrayContaining([
              expect.objectContaining({ account_id: "acc-bank", direction: "DEBIT", amount: "4000.00" }),
              expect.objectContaining({ account_id: "acc-salary", direction: "CREDIT", amount: "5000.00" }),
              expect.objectContaining({ account_id: "acc-tax", direction: "DEBIT", amount: "400.00" }),
              expect.objectContaining({ account_id: "acc-cpf", direction: "DEBIT", amount: "600.00" }),
            ]),
          }),
        }),
      );
      expect(onSuccess).toHaveBeenCalledTimes(1);
    });
  });
});
