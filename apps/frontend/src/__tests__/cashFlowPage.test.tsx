import { render } from "@testing-library/react";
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
vi.mock("@/hooks/useBaseCurrency", () => ({
  useBaseCurrency: () => ({ baseCurrency: "SGD", loading: false }),
}));
vi.mock("@/components/charts/SankeyChart", () => ({
  SankeyChart: () => <div>SankeyChartMock</div>,
}));
vi.mock("@/hooks/useCurrencies", () => ({
  useCurrencies: () => ({ currencies: ["SGD", "USD", "EUR"], loading: false }),
}));
vi.mock("@/lib/api", () => ({
  API_URL: "http://localhost:8000",
  apiOperation: vi.fn(),
  apiOperationDownload: vi.fn(),
}));

describe("CashFlowPage", () => {
  const api = vi.mocked(apiOperation),
    dl = vi.mocked(apiOperationDownload);
  beforeEach(() => {
    dl.mockReset();
    api.mockReset();
    setTestUrl("/reports?tab=cash-flow");
    F.stubUrlAssign();
  });

  it("AC16.14.7 renders loading and error retry states", () =>
    F.assertReportLoadingError(
      api,
      ReportsPage,
      "Loading cash flow",
      "cashflow failed",
      10,
      "cash_flow_reports_cash_flow_get",
    ));
  it("AC16.14.8 AC16.14.9 / test_AC8_13_48 renders summary, activity sections, FX warning, and sankey", () =>
    F.assertCfFullAndSankey(api, ReportsPage));
  it("AC22.7.1 AC-reporting.fe-fetch-budget.8 drills account lineage and lazy-loads/pages line events", () =>
    F.assertCfLineageAndPaging(api, ReportsPage));
  it("AC5.17.1 AC16.14.10 / test_AC8_13_48 exports CSV and refetches on currency and period changes", () =>
    F.assertCfExportAndPeriod(api, dl, ReportsPage));

  it.each(F.CF_RECON_CASES)(
    "AC22.7.3 renders cash reconciliation proof/mismatch disclosures",
    async (overrides, hasTexts, msgRegex, absentTexts) => {
      api.mockResolvedValue(
        F.makeCashFlow({
          start_date: "2026-01-01",
          end_date: "2026-01-31",
          ...overrides,
        }) as never,
      );
      render(<ReportsPage />);
      const rec = await F.fLbl("Cash reconciliation");
      for (const t of hasTexts) expect(rec).toHaveTextContent(t);
      for (const t of absentTexts) expect(rec).not.toHaveTextContent(t);
      expect(F.txt(msgRegex)).toBeInTheDocument();
    },
  );

  it("renders amber 3198 gap badge instead of green Reconciles when opening_stock_adjustment is non-zero", async () => {
    api.mockResolvedValue(
      F.makeCashFlow({
        start_date: "2026-01-01",
        end_date: "2026-03-31",
        summary: {
          operating_activities: "20",
          investing_activities: "0",
          financing_activities: "0",
          net_cash_flow: "20",
          beginning_cash: "100",
          ending_cash: "620",
        },
        cash_bridge: {
          opening_stock_adjustment: "500.00",
          opening_gap_months: ["2025-02"],
          reconciles: true,
        },
        proof_state: "proven",
        proof_reasons: [],
      }) as never,
    );
    render(<ReportsPage />);
    const rec = await F.fLbl("Cash reconciliation");
    expect(rec).toHaveTextContent(/Opening gap adjustment \(3198\)/i);
    expect(rec).toHaveTextContent(/Missing month\(s\): 2025-02/i);
    expect(rec).not.toHaveTextContent("✓ Reconciles");
    expect(F.lnk("Upload missing intermediate statements")).toHaveAttribute(
      "href",
      "/upload?month=2025-02",
    );
  });

  it("blocks green Reconciles when opening_gap_months is non-empty even with zero adjustment", async () => {
    api.mockResolvedValue(
      F.makeCashFlow({
        start_date: "2026-01-01",
        end_date: "2026-03-31",
        cash_bridge: {
          opening_stock_adjustment: "0.00",
          opening_gap_months: ["2026-02"],
          reconciles: true,
        },
        proof_state: "proven",
        proof_reasons: [],
      }) as never,
    );
    render(<ReportsPage />);
    const rec = await F.fLbl("Cash reconciliation");
    expect(rec).toHaveTextContent(/Opening gap adjustment \(3198\)/i);
    expect(rec).not.toHaveTextContent("✓ Reconciles");
    expect(F.lnk("Upload missing intermediate statements")).toHaveAttribute(
      "href",
      "/upload?month=2026-02",
    );
  });
}); // AC-reporting.fe-ia-reports.10 AC-reporting.fe-ia-reports.12 AC-reporting.fe-report-surfaces.16 AC-reporting.fe-report-surfaces.17 AC-reporting.fe-report-surfaces.18 AC-reporting.report-integrity.3
