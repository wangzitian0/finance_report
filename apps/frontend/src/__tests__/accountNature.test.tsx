// #3508 slice 5: a person says what an account is. A suggestion is pre-selected, and only a click saves it.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AccountFormModal from "@/components/accounts/AccountFormModal";
import UnclassifiedAccounts from "@/components/accounts/UnclassifiedAccounts";
import { AccountsPanel } from "@/components/settings/SettingsPanels";
import { apiOperation } from "@/lib/api";
import type { Account } from "@/lib/types";

const showToast = vi.fn();
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast }) }));
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
const api = vi.mocked(apiOperation);

const LIST = "list_accounts_accounts_get";
const CREATE = "create_account_accounts_post";
const UPDATE = "update_account_accounts__account_id__put";
const SUGGEST = "suggest_account_natures_accounts_nature_suggestions_post";
const READINESS = "get_opening_balance_readiness_status_accounts_opening_balance_readiness_get";
const QUESTION = "What is this account?";

const account = (overrides: Partial<Account>): Account => ({
  id: "a1", user_id: "u1", name: "DBS Savings", type: "ASSET", currency: "SGD", code: null, parent_id: null,
  description: null, is_active: true, is_system: false, balance: "0.00", nature: null, suggested_nature: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", ...overrides,
});

const SAVINGS = account({ id: "a1", name: "DBS Savings", suggested_nature: "cash" });
const VISA = account({ id: "a2", name: "Visa", type: "LIABILITY" });
const CAPITAL = account({ id: "a3", name: "Capital", type: "EQUITY", suggested_nature: "owner_equity" });
const SALARY = account({ id: "a4", name: "Salary", type: "INCOME", nature: "operating_income" });

/** A server that stores the confirmed natures, so a refetch shows what was saved. */
function serveAccounts(
  accounts: Account[],
  rejected: Record<string, string> = {},
  model: Record<string, Account["suggested_nature"]> | Error = {},
) {
  const stored = accounts.map((item) => ({ ...item }));
  api.mockImplementation((async (operation: string, request?: unknown) => {
    if (operation === READINESS) return { needs_opening_balance: false };
    if (operation === LIST) return { items: stored.map((item) => ({ ...item })), total: stored.length };
    if (operation === UPDATE) {
      const { path, body } = request as { path: { account_id: string }; body: Partial<Account> };
      if (rejected[path.account_id]) throw new Error(rejected[path.account_id]);
      const row = stored.find((item) => item.id === path.account_id)!;
      Object.assign(row, body);
      return row;
    }
    if (operation === SUGGEST) {
      // The server stores the answers of the model as suggestions; no account is classified by them.
      if (model instanceof Error) throw model;
      for (const [id, nature] of Object.entries(model)) stored.find((item) => item.id === id)!.suggested_nature = nature;
      return { asked: stored.filter((item) => !item.nature).length, suggested: Object.keys(model).length };
    }
    throw new Error(`Unexpected operation ${operation}`);
  }) as never);
}

const updates = () => api.mock.calls.filter(([operation]) => String(operation) === UPDATE);
const choices = (select: HTMLElement) => within(select).getAllByRole("option").map((option) => option.getAttribute("value"));
const choose = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  api.mockReset();
  showToast.mockReset();
});

describe("the account form", () => {
  const open = (props: Partial<Parameters<typeof AccountFormModal>[0]> = {}) =>
    render(<AccountFormModal isOpen onClose={vi.fn()} onSuccess={vi.fn()} {...props} />);

  it("offers only the natures of the account type, without the system ones", () => {
    open();

    expect(choices(screen.getByLabelText(QUESTION))).toEqual([
      "", "cash", "listed_security", "fund", "restricted_compensation", "property", "investment_property",
      "retirement_and_insurance", "receivable", "other_asset", "tax_receivable",
    ]);
    expect(screen.getByRole("option", { name: "Bank account or cash" })).toBeInTheDocument();

    choose("Type *", "EQUITY");
    expect(choices(screen.getByLabelText(QUESTION))).toEqual(["", "owner_equity"]);
  });

  it("creates with the chosen nature, and drops a choice that the new type cannot have", async () => {
    api.mockResolvedValue(VISA as never);
    open();

    choose(QUESTION, "cash");
    choose("Type *", "LIABILITY");
    expect(screen.getByLabelText(QUESTION)).toHaveValue("");
    choose(QUESTION, "credit_card");
    fireEvent.change(screen.getByPlaceholderText("e.g., Cash on Hand"), { target: { value: "Visa" } });
    fireEvent.click(screen.getByRole("button", { name: "Create Account" }));

    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(CREATE, {
        body: { name: "Visa", code: null, type: "LIABILITY", currency: "SGD", description: null, nature: "credit_card" },
      }),
    );
  });

  it("shows the suggestion, and a save that did not take it confirms nothing", async () => {
    api.mockResolvedValue(SAVINGS as never);
    open({ editAccount: SAVINGS });

    expect(screen.getByLabelText(QUESTION)).toHaveValue("");
    expect(screen.getByText(/Suggested: Bank account or cash/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(UPDATE, {
        path: { account_id: "a1" },
        body: { name: "DBS Savings", code: null, is_active: true },
      }),
    );
    expect(Object.keys((updates()[0][1] as { body: object }).body)).toHaveLength(3);
  });

  it("confirms the suggestion when the person takes it and saves", async () => {
    api.mockResolvedValue(SAVINGS as never);
    open({ editAccount: SAVINGS });

    fireEvent.click(screen.getByRole("button", { name: "Use suggestion" }));
    expect(screen.getByLabelText(QUESTION)).toHaveValue("cash");
    expect(api).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(UPDATE, {
        path: { account_id: "a1" },
        body: { name: "DBS Savings", code: null, is_active: true, nature: "cash" },
      }),
    );
  });

  it.each([
    ["a confirmed nature that the person removes", account({ nature: "cash" }), "", { nature: null }],
    ["a suggestion that the person turns down", SAVINGS, "", {}],
    ["a confirmed nature that stays", account({ nature: "cash", suggested_nature: "cash" }), "cash", {}],
  ])("sends only a change: %s", async (_case, editAccount, value, expected) => {
    api.mockResolvedValue(editAccount as never);
    open({ editAccount });

    choose(QUESTION, value);
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(UPDATE, {
        path: { account_id: "a1" },
        body: { name: "DBS Savings", code: null, is_active: true, ...expected },
      }),
    );
    expect(Object.keys((updates()[0][1] as { body: object }).body)).toHaveLength(3 + Object.keys(expected).length);
  });

  it("shows a nature that the system set, and never changes it", async () => {
    const reserve = account({ name: "Valuation Adjustment Reserve", type: "EQUITY", nature: "valuation_reserve" });
    api.mockResolvedValue(reserve as never);
    open({ editAccount: reserve });

    expect(screen.queryByLabelText(QUESTION)).not.toBeInTheDocument();
    expect(screen.getByText("Revaluation reserve")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(updates()).toHaveLength(1));
    expect((updates()[0][1] as { body: object }).body).not.toHaveProperty("nature");
  });
});

describe("unclassified accounts", () => {
  const review = async () => fireEvent.click(await screen.findByRole("button", { name: /Review \d+ accounts?/ }));

  it("says that it is checking, and offers a retry when the check fails", async () => {
    api.mockRejectedValueOnce(new Error("offline"));
    render(<UnclassifiedAccounts />);
    expect(screen.getByText("Checking for unclassified accounts…")).toBeInTheDocument();

    expect(await screen.findByText(/Couldn't check for unclassified accounts/)).toBeInTheDocument();
    serveAccounts([SAVINGS]);
    fireEvent.click(screen.getByRole("button", { name: "Retry account check" }));
    expect(await screen.findByText("1 account is unclassified.")).toBeInTheDocument();
  });

  it("shows nothing when every account is classified", async () => {
    serveAccounts([SALARY]);
    const { container } = render(<UnclassifiedAccounts />);

    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(api).toHaveBeenCalledWith(LIST, { query: { limit: 500, offset: 0 } });
  });

  it("reads every page of the account list", async () => {
    api.mockImplementation((async (_operation: string, request: { query: { offset: number } }) =>
      request.query.offset === 0
        ? { items: [SAVINGS], total: 501 }
        : { items: [VISA], total: 501 }) as never);
    render(<UnclassifiedAccounts />);

    expect(await screen.findByText("2 accounts are unclassified.")).toBeInTheDocument();
    expect(api).toHaveBeenCalledWith(LIST, { query: { limit: 500, offset: 500 } });
  });

  it("confirms nothing before the click, then confirms the chosen accounts together", async () => {
    serveAccounts([SAVINGS, VISA, CAPITAL, SALARY]);
    render(<UnclassifiedAccounts />);
    await review();

    expect(screen.getByLabelText("What is DBS Savings?")).toHaveValue("cash");
    expect(screen.getByLabelText("What is Capital?")).toHaveValue("owner_equity");
    expect(screen.getByLabelText("What is Visa?")).toHaveValue("");
    expect(screen.queryByLabelText("What is Salary?")).not.toBeInTheDocument();
    expect(updates()).toEqual([]);

    choose("What is Capital?", "");
    expect(screen.getByRole("button", { name: "Confirm 1 account" })).toBeEnabled();
    choose("What is Visa?", "credit_card");
    fireEvent.click(screen.getByRole("button", { name: "Confirm 2 accounts" }));

    await waitFor(() => expect(showToast).toHaveBeenCalledWith("2 accounts confirmed", "success"));
    expect(updates().map(([, request]) => request)).toEqual([
      { path: { account_id: "a1" }, body: { nature: "cash" } },
      { path: { account_id: "a2" }, body: { nature: "credit_card" } },
    ]);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(await screen.findByText("1 account is unclassified.")).toBeInTheDocument();
  });

  it("keeps what could not be saved, with the reason, and lets the person try again", async () => {
    serveAccounts([SAVINGS, CAPITAL], { a3: "Account is locked" });
    render(<UnclassifiedAccounts />);
    await review();
    fireEvent.click(screen.getByRole("button", { name: "Confirm 2 accounts" }));

    expect(await screen.findByText("1 confirmed, 1 not saved. Check the errors and try again.")).toBeInTheDocument();
    expect(screen.getByText("Account is locked")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByLabelText("What is DBS Savings?")).not.toBeInTheDocument());
    expect(screen.getByLabelText("What is Capital?")).toHaveValue("owner_equity");
    expect(showToast).not.toHaveBeenCalled();

    serveAccounts([CAPITAL]);
    fireEvent.click(screen.getByRole("button", { name: "Confirm 1 account" }));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("1 account confirmed", "success"));
  });
});

describe("suggestions of the model", () => {
  const ask = () => fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));

  async function openDialog() {
    render(<UnclassifiedAccounts />);
    fireEvent.click(await screen.findByRole("button", { name: /^Review / }));
  }

  it("asks only on a click, pre-selects the answers and saves only what the person confirms", async () => {
    serveAccounts([SAVINGS, VISA], {}, { a2: "loan" });
    await openDialog();
    expect(api.mock.calls.filter(([operation]) => String(operation) === SUGGEST)).toEqual([]);

    ask();

    await waitFor(() => expect(screen.getByLabelText("What is Visa?")).toHaveValue("loan"));
    expect(screen.getByText("The AI made 1 suggestion. Check it before you confirm.")).toBeInTheDocument();
    expect(updates()).toEqual([]);

    choose("What is Visa?", "credit_card");
    fireEvent.click(screen.getByRole("button", { name: "Confirm 2 accounts" }));

    await waitFor(() => expect(showToast).toHaveBeenCalledWith("2 accounts confirmed", "success"));
    expect(updates().map(([, request]) => request)).toEqual([
      { path: { account_id: "a1" }, body: { nature: "cash" } },
      { path: { account_id: "a2" }, body: { nature: "credit_card" } },
    ]);
  });

  it("keeps a choice that the person made before the answer arrived", async () => {
    serveAccounts([VISA], {}, { a2: "loan" });
    await openDialog();
    choose("What is Visa?", "credit_card");

    ask();

    expect(await screen.findByText(/The AI made 1 suggestion/)).toBeInTheDocument();
    expect(screen.getByLabelText("What is Visa?")).toHaveValue("credit_card");
  });

  it("says that the model could not tell", async () => {
    serveAccounts([VISA]);
    await openDialog();

    ask();

    expect(await screen.findByText("The AI could not tell what these accounts are.")).toBeInTheDocument();
  });

  it("shows why the model gave no answer and leaves the choices", async () => {
    serveAccounts([SAVINGS], {}, new Error("Model call failed (timeout): slow"));
    await openDialog();

    ask();

    expect(await screen.findByText("Model call failed (timeout): slow")).toBeInTheDocument();
    expect(screen.getByLabelText("What is DBS Savings?")).toHaveValue("cash");
    expect(screen.getByRole("button", { name: "Suggest with AI" })).toBeEnabled();
  });

  it("offers nothing to ask when only equity accounts are unclassified", async () => {
    serveAccounts([CAPITAL]);
    await openDialog();

    expect(screen.getByLabelText("What is Capital?")).toHaveValue("owner_equity");
    expect(screen.queryByRole("button", { name: "Suggest with AI" })).not.toBeInTheDocument();
  });
});

describe("the accounts tab", () => {
  it("marks the unclassified rows and offers to review them", async () => {
    serveAccounts([SAVINGS, SALARY]);
    render(<AccountsPanel />);

    const row = await screen.findByTestId("account-row-a1");
    expect(within(row).getByText("Unclassified")).toBeInTheDocument();
    expect(within(screen.getByTestId("account-row-a4")).queryByText("Unclassified")).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Review 1 account" })).toBeInTheDocument();
  });
});
