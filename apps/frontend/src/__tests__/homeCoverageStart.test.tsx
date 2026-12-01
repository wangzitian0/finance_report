import { render as R, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import HomePage from "@/app/(main)/page";
import { apiOperation } from "@/lib/api";
import { setTestUrl, testUrl } from "./helpers/nextNavigation";
import * as X from "./helpers/shellTestFixtures";

vi.mock(
  "next/link",
  async () => (await import("./helpers/shellTestFixtures")).linkMock,
);
vi.mock(
  "next/navigation",
  async () => (await import("./helpers/nextNavigation")).nextNavigationMock,
);
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);
let start: string | null = "2026-07-01",
  latestEnd: string | null = null;

describe("Home coverage (#2646)", () => {
  beforeEach(() => {
    api.mockReset();
    start = "2026-07-01";
    latestEnd = null;
    setTestUrl("/?end=2026-10-22");
    X.mockApiMap(
      api,
      X.makeCoverageRoutes(
        () => start,
        () => latestEnd,
      ),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("bounds default/All & disables Previous", () =>
    X.runHomeCoverageBounds(api, () => R(<HomePage />), setTestUrl));
  it("unbounded 1Y & jump to latest", () =>
    X.runHomeCoverageJump(
      () => R(<HomePage />),
      (s, l) => {
        start = s;
        latestEnd = l;
      },
      setTestUrl,
      testUrl,
    ));

  it("shows degraded status alert when suggestions_chat_suggestions_get returns HTTP 503", async () => {
    const routes = X.makeCoverageRoutes(
      () => start,
      () => latestEnd,
    );
    const jsonRes = (status: number, body: unknown) => ({
      ok: status >= 200 && status < 300,
      status,
      text: () => Promise.resolve(JSON.stringify(body)),
      json: () => Promise.resolve(body),
      headers: { get: () => null },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/chat/suggestions") {
        return jsonRes(503, {
          error_id: "service_unavailable",
          detail: "Advisor suggestions are temporarily unavailable.",
          request_id: "req-503",
        });
      }
      if (url.pathname === "/api/reports/coverage") {
        return jsonRes(
          200,
          routes.report_coverage_reports_coverage_get({
            query: { as_of_date: url.searchParams.get("as_of_date") },
          }),
        );
      }
      if (url.pathname === "/api/reports/balance-sheet") {
        return jsonRes(
          200,
          routes.balance_sheet_reports_balance_sheet_get({
            query: { as_of_date: url.searchParams.get("as_of_date") },
          }),
        );
      }
      if (url.pathname === "/api/reports/income-statement") {
        return jsonRes(200, routes.income_statement_reports_income_statement_get);
      }
      if (url.pathname === "/api/reports/cash-flow") {
        return jsonRes(200, routes.cash_flow_reports_cash_flow_get);
      }
      if (url.pathname === "/api/reconciliation/stats") {
        return jsonRes(200, routes.reconciliation_stats_reconciliation_stats_get);
      }
      if (url.pathname === "/api/reports/currencies") {
        return jsonRes(200, routes.get_available_currencies_reports_currencies_get);
      }
      if (url.pathname === "/api/users/me/settings/base-currency") {
        return jsonRes(200, routes.get_base_currency_users_me_settings_base_currency_get);
      }
      return jsonRes(200, { items: [], total: 0 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { apiOperation: realApiOperation } =
      await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    api.mockImplementation((...args) => realApiOperation(...args));

    R(<HomePage />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/unavailable/i);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/chat/suggestions"),
      expect.any(Object),
    );
  });
});
