import { describe, expect, it } from "vitest";
import {
  formatCategoryLabel,
  getCategoriesForDirection,
} from "@/lib/extraction/categories";

describe("transaction categories", () => {
  it("offers interest paid and income tax for money out only", () => {
    const out = getCategoriesForDirection("OUT").map((option) => option.value);
    const moneyIn = getCategoriesForDirection("IN").map((option) => option.value);
    for (const category of ["INTEREST_EXPENSE", "INCOME_TAX"] as const) {
      expect(out).toContain(category);
      expect(moneyIn).not.toContain(category);
    }
    expect(formatCategoryLabel("INTEREST_EXPENSE")).toBe("Interest Expense");
    expect(formatCategoryLabel("INCOME_TAX")).toBe("Income Tax");
  });
});
