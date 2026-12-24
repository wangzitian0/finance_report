import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import StatementReviewPage from "@/app/(main)/statements/[id]/page";
import { ToastProvider } from "@/components/ui/Toast";
import { apiOperation } from "@/lib/api";
import * as F from "./helpers/statementTestFixtures";

vi.mock("@/lib/api", async (o) => ({
  ...(await o<typeof import("@/lib/api")>()),
  apiOperation: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ replace: vi.fn(), push: vi.fn() })),
  useParams: vi.fn(() => ({ id: "s1" })),
  useSearchParams: vi.fn(() => new URLSearchParams()),
}));

const api = vi.mocked(apiOperation);
const { stmt, noEnvStmt, custLbl, createAcc } = F.REV;
const account = (id: string, name: string) => ({ id, name, type: "ASSET", currency: "SGD", is_active: true });

/** The review page of a DBS statement of the account ending 2222, over the accounts that the user holds. */
function renderPage(...accounts: ReturnType<typeof account>[]) {
  const posted: unknown[] = [];
  F.mockStmtApi(api, {
    stmt: { ...stmt, account_last4: "2222" },
    rev: { ...noEnvStmt, account_last4: "2222" },
    extra: (op, req) => {
      if (op === F.OP.ACCTS) return Promise.resolve({ items: accounts });
      if (op !== F.OP.ACCT_POST) return undefined;
      posted.push(req?.body);
      return Promise.resolve(account("acc-new", "DBS ••2222"));
    },
  });
  F.ren(
    <ToastProvider>
      <StatementReviewPage />
    </ToastProvider>,
  );
  return posted;
}
const selected = async (option: string) => {
  await screen.findByRole("option", { name: option });
  return screen.getByLabelText(custLbl) as HTMLSelectElement;
};

describe("custody account of a statement that states its number", () => {
  beforeEach(() => vi.clearAllMocks());

  it.each([
    ["another number", "DBS ••1111"],
    ["a longer number that only starts so", "DBS 2222-0001"],
    ["no number in its name", "DBS Savings"],
    ["the number at another bank", "OCBC ••2222"],
  ])("preselects no account that has %s, and offers to create one", async (_case, name) => {
    const posted = renderPage(account("acc-other", name));
    expect((await selected(`${name} (SGD)`)).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: createAcc }));
    await F.wFor(() => expect(posted).toEqual([{ name: "DBS ••2222", type: "ASSET", currency: "SGD" }]));
  });

  it.each(["DBS *2222", "DBS xx2222", "DBS XXXX2222", "DBS 001-900-2222", "DBS 0019002222"])(
    "preselects %s, which carries the number",
    async (name) => {
      renderPage(account("acc-other", "DBS ••1111"), account("acc-own", name));
      const select = await selected(`${name} (SGD)`);
      await F.wFor(() => expect(select.value).toBe("acc-own"));
      expect(screen.queryByRole("button", { name: createAcc })).toBeNull();
    },
  );
});
