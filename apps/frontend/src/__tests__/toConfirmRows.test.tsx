import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { TransactionTable } from "@/components/statements/StatementReview";
import type { BankStatementTransaction } from "@/lib/types";

const row = (id: string, description: string, to_confirm: boolean): BankStatementTransaction => ({
  id,
  statement_id: "s1",
  txn_date: "2026-03-05",
  description,
  amount: "20.00",
  direction: "OUT",
  currency: "SGD",
  confidence_tier: "HIGH",
  to_confirm,
});

describe("rows that nobody is sure of", () => {
  it("shows them first, marked, and counts them", () => {
    render(
      <TransactionTable
        transactions={[row("a", "HAWKER", false), row("b", "XK-4471", true)]}
        currency="SGD"
        statementStatus="approved"
      />,
    );

    expect(screen.getByTestId("to-confirm-count")).toHaveTextContent("1 to confirm");
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
    expect(rows.map((item) => /HAWKER|XK-4471/.exec(item.textContent ?? "")?.[0])).toEqual(["XK-4471", "HAWKER"]);
    expect(within(rows[0]).getByText("To confirm")).toBeInTheDocument();
    expect(within(rows[1]).queryByText("To confirm")).toBeNull();
  });

  it("shows no count when every row is settled", () => {
    render(<TransactionTable transactions={[row("a", "HAWKER", false)]} currency="SGD" statementStatus="approved" />);

    expect(screen.queryByTestId("to-confirm-count")).toBeNull();
  });
});
