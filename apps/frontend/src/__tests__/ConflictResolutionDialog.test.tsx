import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ConflictResolutionDialog } from "@/components/statements/StatementReview";
import { clk, has } from "./helpers/statementTestFixtures";

describe("ConflictResolutionDialog", () => {
  const onClose = vi.fn();
  beforeEach(() => { vi.clearAllMocks(); });

  it("closes empty dialog via overlay, Close, Close modal, and Escape", () => {
    render(<ConflictResolutionDialog isOpen onClose={onClose} otherStatementMatches={[]} />);
    has(["No other account holds the rows of this statement."]);
    fireEvent.click(document.querySelector(".fixed.inset-0 > [aria-hidden='true']")!);
    fireEvent.click(screen.getAllByRole("button", { name: /Close/i }).find((b) => b.textContent?.trim() === "Close")!);
    clk("Close modal");
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(4);
  });

  it("lists a match with an approved statement of another account and offers one confirmation (#2917)", () => {
    const onResolve = vi.fn();
    const other = [{ statement_id: "s9", account_name: "DBS From PDF", matched_rows: 3, total_rows: 3 }];
    const { rerender } = render(<ConflictResolutionDialog isOpen onClose={onClose} otherStatementMatches={other} onResolve={onResolve} />);
    expect(screen.getByRole("dialog")).toHaveTextContent("3 of 3 rows equal an approved statement of DBS From PDF");
    expect(screen.getByRole("link", { name: "Open that statement" })).toHaveAttribute("href", "/statements/s9");
    clk("These rows are different transactions. Continue.");
    expect(onResolve).toHaveBeenCalledTimes(1);
    expect(onResolve).toHaveBeenCalledWith();
    rerender(<ConflictResolutionDialog isOpen onClose={onClose} otherStatementMatches={other} onResolve={onResolve} isResolving />);
    const pending = screen.getByText("Confirming…");
    expect(pending).toBeDisabled();
    fireEvent.click(pending);
    expect(onResolve).toHaveBeenCalledTimes(1);
  });
});
