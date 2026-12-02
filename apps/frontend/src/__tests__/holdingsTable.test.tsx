import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { HoldingsTable } from "@/components/portfolio/Holdings";
import { has, HT_GROUPED, HT_PAIR, HT_PROVENANCE, HT_ZERO_PNL, noTxt, txt } from "./helpers/packageTestFixtures";

describe("HoldingsTable", () => {
  it("renders empty, fractional, grouped, disposed, zero-PnL, sector, and unknown-account rows", () => {
    const { rerender } = render(<HoldingsTable holdings={[]} />);
    expect(txt("No holdings found")).toBeInTheDocument();
    rerender(<HoldingsTable holdings={HT_PAIR} />);
    has(["10.50", "FOO"]); noTxt("GONE");
    rerender(<HoldingsTable holdings={HT_PAIR} showDisposed />);
    expect(txt("GONE")).toBeInTheDocument();
    rerender(<HoldingsTable holdings={HT_GROUPED} />);
    has(["BrokerB", /\$210\.00/, "-16.67%"]);
    rerender(<HoldingsTable holdings={HT_ZERO_PNL} />);
    has(["0.00%", /Technology/, "Unknown"]);
  });

  it("AC22.10.1 AC22.13.2 #1487 renders provenance badges and native-currency notes", () => {
    render(<HoldingsTable holdings={HT_PROVENANCE} />);
    expect(screen.getAllByText("Imported")).toHaveLength(1);
    expect(txt("Manual")).toHaveClass("badge-warning");
    expect(txt("Derived")).toHaveClass("badge-muted");
    noTxt("Unknown");
    expect(txt(/HKD-denominated/)).toBeInTheDocument();
  });

  it("#2920 shows no cost and no profit for a position without a recorded purchase", () => {
    render(<HoldingsTable holdings={[{ ...HT_PAIR[0], cost_basis: null, native_cost_basis: null, unrealized_pnl: null, unrealized_pnl_percent: null }]} />);
    const row = screen.getByText("No purchase recorded").closest("tr");
    expect(row).not.toBeNull();
    expect(row?.textContent).not.toMatch(/0\.00%/);
    expect([4, 5].map((cell) => row?.querySelectorAll("td")[cell]?.textContent)).toEqual(["—", "—"]);
    // The cost column is hidden below the md breakpoint, so the profit cell carries the reason too.
    expect(row?.querySelectorAll("td")[4]?.getAttribute("title")).toBe("No purchase recorded");
  });

  it("UC-32 renders dual-table verification badges across Snapshot Only, Verified Dual-Table, and Drift states", () => {
    render(
      <HoldingsTable
        holdings={[
          { ...HT_PAIR[0], id: "v1", asset_identifier: "SNAP", verification_state: "SNAPSHOT_ONLY" },
          { ...HT_PAIR[0], id: "v2", asset_identifier: "DUAL", verification_state: "VERIFIED_DUAL_TABLE" },
          { ...HT_PAIR[0], id: "v3", asset_identifier: "DRFT", verification_state: "QUANTITY_DRIFT" },
        ]}
      />,
    );
    expect(txt("Snapshot Only")).toHaveClass("badge-muted");
    expect(txt("Verified Dual-Table")).toHaveClass("badge-success");
    expect(txt("Quantity Drift")).toHaveClass("badge-warning");
  });
}); // AC-portfolio.fe-ia-portfolio.1
