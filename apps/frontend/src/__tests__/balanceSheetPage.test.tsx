import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ReportsPage from "@/app/(main)/reports/page";
import { apiOperation, apiOperationDownload } from "@/lib/api";
import { setTestUrl } from "./helpers/nextNavigation";
import * as F from "./helpers/packageTestFixtures";

vi.mock("next/link", async () => ({
  default: (await import("./helpers/packageTestFixtures")).mockLink,
}));
vi.mock(
  "next/navigation",
  async () => (await import("./helpers/nextNavigation")).nextNavigationMock,
);
vi.mock("@/hooks/useCurrencies", () => ({
  useCurrencies: () => ({ currencies: ["SGD", "USD"] }),
}));
vi.mock("@/hooks/useBaseCurrency", () => ({
  useBaseCurrency: () => ({ baseCurrency: "SGD", loading: false }),
}));
vi.mock("@/lib/api", () => ({
  API_URL: "http://localhost:8000",
  apiOperation: vi.fn(),
  apiOperationDownload: vi.fn(),
}));
const api = vi.mocked(apiOperation);

describe("BalanceSheetPage", () => {
  beforeEach(() => {
    vi.mocked(apiOperationDownload).mockReset();
    api.mockReset();
    setTestUrl("/reports?tab=balance-sheet");
  });

  it("renders loading and error retry states", () =>
    F.assertReportLoadingError(
      api,
      ReportsPage,
      "Loading balance sheet",
      "balance failed",
      12,
    ));
  it("renders vector totals, provenance, scope, and refetches by date", () =>
    F.assertBsVectorAndDate(api, ReportsPage));
  it("#2645 renders valuation equity line and excluded holdings with FX warnings", () =>
    F.assertBsValuationAndExcluded(api, ReportsPage));
  it("#1486 renders transit transfers, tree collapse, opening warning, CTA, and equation detail", () =>
    F.assertBsTransitCollapseCta(api, ReportsPage));

  it("opens lineage from account/amount and routes manual valuations to /portfolio", async () => {
    api.mockImplementation(((op: string) =>
      Promise.resolve(
        op === "account_lineage_reports_account_lineage_get"
          ? F.BS_LINEAGE_RESP
          : F.BS_LINEAGE_ASSETS(),
      )) as never);
    render(<ReportsPage />);
    const valLink = await F.fLnk(
      "Valuation: CPF Ordinary Account (cpf balance)",
    );
    expect(valLink).toHaveAttribute("href", "/portfolio?panel=evidence");
    const amtLink = F.lnk(
      "View valuation evidence for Valuation: CPF Ordinary Account (cpf balance)",
    );
    expect(amtLink).toHaveAttribute("href", "/portfolio?panel=evidence");
    fireEvent.click(valLink);
    fireEvent.click(amtLink);
    expect(
      api.mock.calls.filter(
        ([id]) => id === "account_lineage_reports_account_lineage_get",
      ),
    ).toEqual([]);
    const amtBtn = F.btn("View source transactions for Cash");
    expect(amtBtn).toHaveClass("decoration-dotted");
    await F.assertLineageTriggers([amtBtn, F.btn("Cash")], "Opening deposit");
    fireEvent.click(F.btn("Cash"));
    expect(await F.fLnk("january.csv ↗")).toHaveAttribute("href", expect.stringMatching(/^\/statements\//));
    expect(screen.getByText(/2026-01-15 · In .*1,000\.00 · PAYROLL/)).toBeInTheDocument();
  });

  it("shows what shares cost and what they gained as two lines that add up to the total", async () => {
    api.mockImplementation((() => Promise.resolve(F.BS_SHARES())) as never);
    render(<ReportsPage />);
    await F.fBtn("Shares market valuation adjustment");
    const lines = screen.getAllByRole("treeitem").map((line) => line.textContent);
    expect(lines).toEqual([expect.stringMatching(/^Shares.*10,000\.00/), expect.stringMatching(/adjustment.*1,412\.10/)]);
  });

  it("shows neutral No entries yet instead of Balanced when ledger has zero entries", async () => {
    api.mockImplementation(((op: string) =>
      Promise.resolve(
        op === "balance_sheet_reports_balance_sheet_get"
          ? {
              as_of_date: "2026-01-31",
              currency: "SGD",
              assets: [],
              liabilities: [],
              equity: [],
              total_assets: "0.00",
              total_liabilities: "0.00",
              total_equity: "0.00",
              net_income: "0.00",
              unrealized_fx_gain_loss: "0.00",
              net_worth_adjustment_gain_loss: "0.00",
              cta_adjustment: "0.00",
              equation_delta: "0.00",
              is_balanced: true,
              fx_warnings: [],
              excluded_holdings: [],
              opening_balance_warnings: [],
              portfolio_warnings: [],
            }
          : { currency: "SGD", granularity: "monthly", points: [], fx_warnings: [] },
      )) as never);
    render(<ReportsPage />);
    expect(await F.fTxt("No entries yet")).toBeInTheDocument();
    expect(F.txt("No posted entries yet")).toBeInTheDocument();
    expect(screen.queryByText("✓ Balanced")).toBeNull();
  });

  it("UC-43 fetches and renders equation imbalance diagnostics when balance sheet is out of balance", async () => {
    api.mockImplementation(((op: string) => {
      if (op === "balance_sheet_reports_balance_sheet_get") {
        return Promise.resolve({
          as_of_date: "2026-01-31",
          currency: "SGD",
          assets: [],
          liabilities: [],
          equity: [],
          total_assets: "1000.00",
          total_liabilities: "0.00",
          total_equity: "850.00",
          net_income: "0.00",
          unrealized_fx_gain_loss: "0.00",
          net_worth_adjustment_gain_loss: "0.00",
          cta_adjustment: "0.00",
          equation_delta: "150.00",
          is_balanced: false,
          fx_warnings: [],
          excluded_holdings: [],
          opening_balance_warnings: [],
          portfolio_warnings: [],
        });
      }
      if (op === "balance_sheet_diagnostics_reports_balance_sheet_diagnostics_get") {
        return Promise.resolve({
          is_balanced: false,
          equation_delta: "150.00",
          primary_category: "UNPOSTED_DRAFT",
          confidence: 0.9,
          suggested_action:
            "2 file(s) are not in the books. Each says why on its page.",
          details: {},
        });
      }
      return Promise.resolve({
        currency: "SGD",
        granularity: "monthly",
        points: [],
        fx_warnings: [],
      });
    }) as never);
    render(<ReportsPage />);
    expect(await screen.findByTestId("balance-equation-diagnostics")).toBeInTheDocument();
    expect(await screen.findByText("UNPOSTED_DRAFT")).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 file(s) are not in the books. Each says why on its page.",
      ),
    ).toBeInTheDocument();
  });
});
