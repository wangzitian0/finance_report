import { afterEach, beforeEach, describe, it, vi } from "vitest";
import ReportsPage from "@/app/(main)/reports/page";
import { PackageSectionCards } from "@/components/reports/package/shared";
import { personalReportPackageQuery } from "@/hooks/usePersonalReportPackage";
import { readReportFilters } from "@/hooks/useReportFilters";
import { ANALYTICS_EVENTS, track } from "@/lib/observability/analytics";
import { setTestUrl } from "./helpers/nextNavigation";
import * as F from "./helpers/packageTestFixtures";

vi.mock(
  "next/navigation",
  async () => (await import("./helpers/nextNavigation")).nextNavigationMock,
);
vi.mock("@/hooks/useCurrencies", () => ({
  useCurrencies: () => ({ currencies: ["SGD", "USD"], loading: false }),
}));
vi.mock("@/hooks/useBaseCurrency", () => ({
  useBaseCurrency: () => ({ baseCurrency: "SGD", loading: false }),
}));

const mockedDl = vi.hoisted(() => vi.fn());
const mockedApi = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api", async (orig) =>
  (await import("./helpers/packageTestFixtures")).createCompatApiMock(
    orig,
    mockedApi,
    mockedDl,
  ),
);
vi.mock("@/lib/observability/analytics", async (orig) => ({
  ...(await orig<typeof import("@/lib/observability/analytics")>()),
  track: vi.fn(),
}));

describe("PersonalReportPackagePage", () => {
  beforeEach(() => setTestUrl("/reports?tab=package"));
  afterEach(() => {
    mockedDl.mockReset();
    mockedApi.mockReset();
    vi.mocked(track).mockReset();
  });

  it("period URL, start refresh, and snapshot reopen", () =>
    F.assertPkgPeriodAndReopen(mockedApi, readReportFilters, ReportsPage));
  it("loading, unmount, errors, abort, skeleton, print", () =>
    F.assertPkgLoadUnmountAbortPrint(mockedApi, ReportsPage));
  it("#2645 framework gate, TOC, leap year, scope", () =>
    F.assertPkgGateTocLeapScope(mockedApi, ReportsPage));
  it("#3508 opens with the reporting standard of the settings", () =>
    F.assertPkgStandardPreselect(mockedApi, ReportsPage));
  it("snapshots, exports, analytics, errors, timestamps", () =>
    F.assertPkgSnapshotsExports(
      mockedApi,
      mockedDl,
      track,
      ANALYTICS_EVENTS.REPORT_GENERATED,
      ReportsPage,
    ));
  it("HK-like package and stale aborted US-like guard", () =>
    F.assertPkgHkAbortGuard(mockedApi, ReportsPage));
  it(
    "#2727 sections, disclosures",
    () => F.assertPkgSectionsAndAudit(mockedApi, ReportsPage),
  );
  it(
    "lazy line-details, manifest paging, empty/errors",
    () => F.assertPkgLazyDetailsManifest(mockedApi, ReportsPage),
  );
  it("Evidence Lineage dialog, missing anchor, error, source mapping", () =>
    F.assertPkgLineageAndMapping(mockedApi, ReportsPage));
  it("#3508 reopens a version 2 snapshot that was frozen before the policy matrix was removed", () =>
    F.assertPkgFrozenVersion2(mockedApi, ReportsPage));
  it(
    " shared preview cache, stale period hold, framework switch, snapshot invalidation",
    () =>
      F.assertPkgSharedCacheAndHold(
        mockedApi,
        personalReportPackageQuery,
        readReportFilters,
        ReportsPage,
      ),
  );
});

describe("PackageSectionCards", () => {
  it("#2645 discloses opening coverage, revoked evidence, excluded holdings, and missing scope", () =>
    F.assertPkgSectionCardsScope(PackageSectionCards as never));
});
