import { fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import StatementPage from "@/app/(main)/statements/[id]/page";
import { ToastProvider } from "@/components/ui/Toast";
import { ApiError, apiOperation } from "@/lib/api";
import { statementDisplayTitle, statementStatus } from "@/lib/statusLabels";
import * as F from "./helpers/statementTestFixtures";

const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), searchParams: new URLSearchParams() }));
vi.mock("@/lib/api", async (o) => ({
  ...(await o<typeof import("@/lib/api")>()),
  apiOperation: vi.fn(),
  apiOperationDownload: vi.fn(() => import("./helpers/statementTestFixtures").then((m) => m.apiDlMock())),
}));
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ replace: nav.replace, push: nav.push })),
  useParams: vi.fn(() => ({ id: "s1" })),
  useSearchParams: vi.fn(() => nav.searchParams),
}));

const api = vi.mocked(apiOperation),
  R = F.REV,
  { stmt } = R;
const { clk, fChg, fLbl, fTid, has, hasCls, len, noLbl, OP, ren, see, wOp } = F;
const App = () => (
  <ToastProvider>
    <StatementPage />
  </ToastProvider>
);
const open = (o: Parameters<typeof F.mockStmtApi>[1] = {}) => {
  F.mockStmtApi(api, o);
  return ren(<App />);
};

describe("the page of a file", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    nav.searchParams = new URLSearchParams();
  });

  it.each([
    ["parsing", null, null, "Being read"],
    ["approved", "a1", null, "In the books"],
    ["rejected", null, null, "Could not be read"],
    ["parsed", null, null, "Which account is it?"],
    ["parsed", null, "look", "Which account is it?"],
    ["parsed", null, "classify", "Being read"],
    ["parsed", "a1", null, "Not in the books"],
    ["parsed", "a1", "classify", "Being read"],
  ])("says the status of a file that is %s with account %s and run %s", async (status, account_id, active_run_kind, label) => {
    expect(statementStatus({ status, account_id, active_run_kind }).label).toBe(label);
    open({ stmt: { ...stmt, status, account_id, active_run_kind } });
    await see(label);
  });

  it("shows the sentence, the printed balances and what the rows lead to", async () => {
    open({ stmt: { ...stmt, status: "approved", account_id: "a1", validation_error: "The rows lead elsewhere." } });
    expect(await screen.findByTestId("statement-validation-warning")).toHaveTextContent("The rows lead elsewhere.");
    const balances = screen.getByRole("region", { name: "Balances" });
    has(["Opening (SGD)", "Closing (SGD)", "The rows lead to (SGD)"], balances);
    expect(balances).toHaveTextContent("1,400.00");
  });

  it("takes the account that a person says, and the books follow", async () => {
    let account_id: string | null = null;
    open({
      stmt: () => ({ ...stmt, status: account_id ? "approved" : "parsed", account_id }),
      extra: (op, req) => {
        if (op !== OP.SAY_ACCOUNT) return undefined;
        account_id = (req?.body as { account_id: string }).account_id;
        return Promise.resolve({});
      },
    });
    await see("Which account is it?");
    await within(await fLbl(R.acctLbl)).findByRole("option", { name: "DBS Joint (SGD)" });
    await fChg(R.acctLbl, "a2");
    await wOp(api, OP.SAY_ACCOUNT, { path: { statement_id: "s1" }, body: { account_id: "a2" } });
    await see("In the books");
  });

  it("shows why the account was not taken", async () => {
    open({ extra: (op) => (op === OP.SAY_ACCOUNT ? Promise.reject(new ApiError("A run is in progress.", 409)) : undefined) });
    await within(await fLbl(R.acctLbl)).findByRole("option", { name: "DBS Joint (SGD)" });
    await fChg(R.acctLbl, "a2");
    await see("A run is in progress.");
  });

  it("hands a row to the chat", async () => {
    open({ stmt });
    fireEvent.click(await screen.findByRole("button", { name: "Ask AI Assistant about Salary" }));
    expect(nav.push).toHaveBeenCalledWith("/chat");
  });

  it("offers no account for a file that could not be read, and keeps its quarantined rows", async () => {
    open({
      stmt: {
        ...stmt,
        status: "rejected",
        validation_error: "The file is empty.",
        transactions: [],
        quarantined_transactions: [
          { source_row: 1, txn_date: "2024-01-03", description: "Quarantined draft fee", amount: "42.00", direction: "OUT", currency: "SGD", balance_after: null },
        ],
      },
    });
    await see("This file could not be read");
    has(["The file is empty.", /Quarantined draft rows/, "Quarantined draft fee"]);
    noLbl(R.acctLbl);
  });

  it("loads again after a failure and leads back to where the person came from", async () => {
    let failures = 1;
    nav.searchParams = new URLSearchParams("from=attention");
    open({ stmt, extra: (op) => (op === OP.STMT && failures-- > 0 ? Promise.reject(new Error("network fail")) : undefined) });
    await see(R.fStmt);
    has(["network fail"]);
    clk("Retry");
    await see("statement.pdf");
    expect(screen.getByRole("link", { name: R.backAtt })).toHaveAttribute("href", R.attUrl);
  });

  it.each(R.previewCases)("preview %s", async (original_filename, file_path, hasPrev) => {
    open({ stmt: { ...stmt, original_filename, file_path } });
    const wb = await fTid(R.wb);
    expect(await within(wb).findAllByText("Salary")).not.toHaveLength(0);
    len(within(wb).queryAllByRole("heading", { name: R.pdfH }), hasPrev ? 1 : 0);
    const rows = within(wb).getByRole("region", { name: "Transactions" }).parentElement;
    hasCls(rows, hasPrev ? "xl:col-span-7" : "xl:col-span-12");
  });

  it("names a file without a name after its bank and days", () => {
    expect(statementDisplayTitle({ original_filename: "", institution: "DBS", period_start: "2026-01-01", period_end: "2026-01-31" })).toBe("DBS (2026-01-01 – 2026-01-31)");
  });
});
