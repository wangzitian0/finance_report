import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AccountFormModal from "@/components/accounts/AccountFormModal";
import { apiOperation } from "@/lib/api";

vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);

describe("AccountFormModal", () => {
  beforeEach(() => {
    api.mockReset();
  });

  it("submits create_account_accounts_post and calls onSuccess/onClose", async () => {
    const created = {
      id: "acc-new",
      user_id: "u1",
      name: "Operating Checking",
      code: "1010",
      type: "ASSET" as const,
      currency: "SGD",
      parent_id: null,
      is_active: true,
      is_system: false,
      description: null,
      balance: "0.00",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    };
    api.mockResolvedValueOnce(created as never);
    const onClose = vi.fn();
    const onSuccess = vi.fn();

    render(<AccountFormModal isOpen onClose={onClose} onSuccess={onSuccess} initialType="ASSET" />);

    fireEvent.change(screen.getByPlaceholderText("e.g., Cash on Hand"), {
      target: { value: "Operating Checking" },
    });
    fireEvent.change(screen.getByPlaceholderText("e.g., 1000"), {
      target: { value: "1010" },
    });
    fireEvent.change(screen.getByLabelText("Currency *"), {
      target: { value: "SGD" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create Account" }));

    await waitFor(() => {
      expect(api).toHaveBeenCalledWith("create_account_accounts_post", {
        body: {
          name: "Operating Checking",
          code: "1010",
          type: "ASSET",
          currency: "SGD",
          description: null,
        },
      });
    });
    expect(onSuccess).toHaveBeenCalledWith(created);
    expect(onClose).toHaveBeenCalled();
  });

  it("submits update_account_accounts__account_id__put and surfaces API errors", async () => {
    api.mockRejectedValueOnce(new Error("Account hierarchy cannot contain cycles"));
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    const editAccount = {
      id: "acc-1",
      user_id: "u1",
      name: "Root Asset",
      code: "1000",
      type: "ASSET" as const,
      currency: "SGD",
      parent_id: null,
      is_active: true,
      is_system: false,
      description: null,
      balance: "0.00",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    };

    render(<AccountFormModal isOpen onClose={onClose} onSuccess={onSuccess} editAccount={editAccount} />);
    fireEvent.change(screen.getByPlaceholderText("e.g., Cash on Hand"), {
      target: { value: "Root Updated" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => {
      expect(api).toHaveBeenCalledWith("update_account_accounts__account_id__put", {
        path: { account_id: "acc-1" },
        body: { name: "Root Updated", code: "1000", is_active: true },
      });
    });
    expect(await screen.findByText("Account hierarchy cannot contain cycles")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });
});
