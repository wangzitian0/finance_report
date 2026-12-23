import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { PackageSectionCards } from "@/components/reports/package/shared";
import { UnconfirmedCashAccounts } from "@/components/reports/UnconfirmedCashAccounts";
import { ReportingStandardPanel } from "@/components/settings/ReportingStandardPanel";
import { apiOperation } from "@/lib/api";
import { makePackageDoc } from "./helpers/packageTestFixtures";

vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const showToast = vi.fn();
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast }) }));

const api = vi.mocked(apiOperation);
const READ = "get_reporting_standard_users_me_settings_reporting_standard_get";
const WRITE = "update_reporting_standard_users_me_settings_reporting_standard_put";

const renderPanel = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ReportingStandardPanel />
    </QueryClientProvider>,
  );

beforeEach(() => {
  api.mockReset();
  showToast.mockReset();
});

it("#3508 shows the saved reporting standard and saves a new choice at once", async () => {
  let stored = "personal_us_gaap_like";
  api.mockImplementation((async (operation: string, request?: { body?: { reporting_standard: string } }) => {
    if (operation === WRITE) stored = request!.body!.reporting_standard;
    return { reporting_standard: stored };
  }) as never);
  renderPanel();
  const select = screen.getByLabelText("Reporting standard");
  await waitFor(() => expect(select).toHaveValue("personal_us_gaap_like"));

  fireEvent.change(select, { target: { value: "personal_hkfrs_like" } });

  await waitFor(() => expect(api).toHaveBeenCalledWith(WRITE, { body: { reporting_standard: "personal_hkfrs_like" } }));
  await waitFor(() => expect(select).toHaveValue("personal_hkfrs_like"));
  expect(showToast).toHaveBeenCalledWith("Reporting standard saved", "success");
});

it("#3508 disables the choice and says why when the standard cannot be read", async () => {
  api.mockImplementation((async (operation: string) => {
    if (operation === READ) throw new Error("Network Error");
    return {};
  }) as never);
  renderPanel();
  await screen.findByText("Not available");
  expect(screen.getByLabelText("Reporting standard")).toBeDisabled();
});

it("#3508 names the accounts for which it is open whether they are cash", () => {
  const { container, rerender } = render(<UnconfirmedCashAccounts names={[]} />);
  expect(container).toBeEmptyDOMElement();

  rerender(<UnconfirmedCashAccounts names={["Old bank", "Mystery box"]} />);

  expect(screen.getByText(/not confirmed which of these accounts are cash: Old bank, Mystery box\./)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Set their nature" })).toHaveAttribute("href", "/settings?tab=accounts");
});

it("#3508 shows those accounts in the cash-flow section of the package", () => {
  const fixture = makePackageDoc().sections;
  const sections = { ...fixture, cash_flow: { ...fixture.cash_flow, unconfirmed_cash_accounts: ["Old bank"] } };

  render(<PackageSectionCards sections={sections as never} />);

  expect(screen.getByText(/which of these accounts are cash: Old bank\./)).toBeInTheDocument();
});
