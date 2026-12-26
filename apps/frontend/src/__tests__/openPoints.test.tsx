import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AuditPage from "@/app/(main)/audit/page";
import { HomeActionBanner } from "@/components/home/HomeActionBanner";
import { OpenPointsBell } from "@/components/OpenPoints";
import { PackageReadinessSection } from "@/components/reports/package/shared";
import { apiOperation } from "@/lib/api";
import type { PersonalReportPackageReadinessResponse } from "@/lib/types";
import { setTestUrl } from "./helpers/nextNavigation";

vi.mock("next/link", async () => (await import("./helpers/shellTestFixtures")).linkMock);
vi.mock("next/navigation", async () => (await import("./helpers/nextNavigation")).nextNavigationMock);
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);

const POINTS = [
  { kind: "file", says: "DBS Savings: no file covers 2026-02.", href: "/upload?month=2026-02", amount: "40.00", currency: "SGD" },
  { kind: "payer", says: "AH KOW: SGD 120.00 paid, and no file says what for.", href: "/audit?tab=needs-you#payers", amount: "120.00", currency: "SGD" },
  { kind: "account", says: "Say what kind of account Flat is.", href: "/settings?tab=accounts", amount: null, currency: null },
] as const;

/** The package carries the list that the server made for its as-of date. */
const READINESS = {
  package_id: "personal-financial-report-package",
  state: "ready",
  label: "Ready",
  action_href: "/reports?tab=package",
  blocking_count: 0,
  blockers: [],
  open_points: [...POINTS],
} as PersonalReportPackageReadinessResponse;

describe("one list of open points", () => {
  beforeEach(() => {
    setTestUrl("/audit?tab=needs-you");
    api.mockImplementation(((operation: string) => {
      if (operation === "open_points_book_open_get") return Promise.resolve({ items: POINTS, total: POINTS.length });
      if (operation === "list_payers_book_payers_get") return Promise.resolve({ items: [], total: 0 });
      return Promise.resolve({ items: [], total: 0 });
    }) as never);
  });

  it("shows the same number and the same first point on home, the bell, Audit and the package", async () => {
    render(
      <>
        <div data-testid="home"><HomeActionBanner /></div>
        <div data-testid="bell"><OpenPointsBell /></div>
        <div data-testid="audit"><AuditPage /></div>
        <div data-testid="package"><PackageReadinessSection readiness={READINESS} /></div>
      </>,
    );
    const home = within(screen.getByTestId("home"));
    expect(await home.findByRole("heading", { name: "3 points are open" })).toBeInTheDocument();
    expect(home.getByRole("link", { name: POINTS[0].says })).toBeInTheDocument();

    expect(within(screen.getByTestId("bell")).getByRole("link", { name: "3 points are open" })).toHaveTextContent("3");

    const audit = within(screen.getByTestId("audit"));
    expect(await audit.findByTestId("needs-you-count")).toHaveTextContent("3");
    const listed = within(await audit.findByTestId("open-points")).getAllByRole("link");
    expect(listed.map((link) => link.textContent)).toEqual(POINTS.map((point) => point.says));

    const packageSection = within(screen.getByTestId("package"));
    expect(packageSection.getByText("Ready. 3 points are open.")).toBeInTheDocument();
    expect(packageSection.getAllByRole("link").map((link) => link.textContent).slice(1)).toEqual(POINTS.map((point) => point.says));
  });

  it("shows the first ten in the package and leads to all of them", () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ ...POINTS[1], says: `SHOP ${i}: SGD 10.00 paid, and no file says what for.` }));
    render(<PackageReadinessSection readiness={{ ...READINESS, open_points: many }} />);
    expect(screen.getAllByRole("link", { name: /^SHOP/ })).toHaveLength(10);
    expect(screen.getByRole("link", { name: "Show all 12 open points" })).toHaveAttribute("href", "/audit?tab=needs-you");
  });
});
