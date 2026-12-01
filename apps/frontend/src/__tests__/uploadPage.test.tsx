import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import UploadPage from "@/app/(main)/upload/page";
import { ToastProvider } from "@/components/ui/Toast";
import { apiOperation } from "@/lib/api";
import { apiOperationAllPages } from "@/lib/apiPages";

vi.mock("next/link", async () => ({
  default: (await import("./helpers/packageTestFixtures")).mockLink,
}));
vi.mock(
  "next/navigation",
  async () => (await import("./helpers/nextNavigation")).nextNavigationMock,
);
vi.mock("@/lib/api", () => ({
  apiOperation: vi.fn(),
  apiOperationUpload: vi.fn(),
}));
vi.mock("@/lib/apiPages", () => ({
  apiOperationAllPages: vi.fn(),
}));

const api = vi.mocked(apiOperation);
const apiAll = vi.mocked(apiOperationAllPages);

function wrap(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <QueryClientProvider client={client}>
      <ToastProvider>{ui}</ToastProvider>
    </QueryClientProvider>
  );
}

describe("UploadPage workspace (UC-06, UC-07, UC-09)", () => {
  beforeEach(() => {
    api.mockReset();
    apiAll.mockReset();
    apiAll.mockImplementation(async (op: string) => {
      if (op === "list_statements_statements_get") {
        return {
          items: [
            {
              id: "stmt-1",
              original_filename: "dbs_jan_2025.pdf",
              institution: "DBS Bank",
              period_start: "2025-01-01",
              period_end: "2025-01-31",
              opening_balance: "1000.00",
              closing_balance: "1500.00",
              currency: "SGD",
              status: "parsed",
              confidence_score: 94,
              balance_validated: true,
            },
          ],
          total: 1,
        } as never;
      }
      return { items: [], total: 0 } as never;
    });
    api.mockImplementation(async (op: string) => {
      if (op === "list_statement_coverage_statements_coverage_get") {
        return {
          as_of: "2025-02-01",
          items: [
            {
              account_id: "acc-1",
              account_name: "DBS Savings",
              cadence: "monthly",
              currency: "SGD",
              latest_source_date: "2025-01-31",
              latest_confirmed_balance: "1500.00",
              is_stale: false,
              issues: [
                {
                  type: "gap",
                  period_start: "2025-02-01",
                  period_end: "2025-02-28",
                },
              ],
            },
          ],
        } as never;
      }
      if (op === "workflow_status_workflow_status_get") {
        return {
          pending_review_statements: 1,
          pending_matches: 0,
          unmatched_transactions: 0,
          readiness: { package_ready: false, blockers: [] },
        } as never;
      }
      return { items: [] } as never;
    });
  });

  it("renders uploaded statements list and StatementCoverageCard continuity gap", async () => {
    render(wrap(<UploadPage />));

    expect(
      await screen.findByText("dbs_jan_2025.pdf"),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("region", { name: "Statement coverage" }),
    ).toBeInTheDocument();
    expect(screen.getByText("DBS Savings")).toBeInTheDocument();
    expect(screen.getByText("CSV import")).toBeInTheDocument();
    await waitFor(() =>
      expect(apiAll).toHaveBeenCalledWith(
        "list_statements_statements_get",
        expect.any(Object),
      ),
    );
  });
});
