import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { BookRowTable, PayersToConfirm, type BookRow } from "@/components/statements/BookRows";
import { ToastProvider } from "@/components/ui/Toast";
import { apiOperation } from "@/lib/api";
import { createAppQueryClient } from "@/lib/queryClient";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/api", async (original) => ({ ...(await original<typeof import("@/lib/api")>()), apiOperation: vi.fn() }));

const CATEGORIES = [
  { code: "SALARY", label: "Salary", side: "IN", meaning: "Pay" },
  { code: "GROCERIES", label: "Groceries", side: "OUT", meaning: "Food" },
  { code: "DINING", label: "Dining", side: "OUT", meaning: "Eating out" },
  { code: "TRANSFER", label: "Transfer", side: "EITHER", meaning: "Between own accounts" },
];
const row = (id: string, text: string, more: Partial<BookRow> = {}): BookRow => ({
  id, text, picture: "", on: "2026-01-31", money_in: false, amount: "30.00", currency: "SGD", balance_after: null, event_id: `e-${id}`,
  transfer_with: null, payer: `out ${text}`, category: "GROCERIES", reason: "", by_person: false, single: false, to_confirm: false, ...more,
});
const said = () => vi.mocked(apiOperation).mock.calls.filter(([id]) => id === "put_judgement_book_judgements_put").map(([, request]) => (request as { body: unknown }).body);
const show = (node: React.ReactNode) => render(<QueryClientProvider client={createAppQueryClient()}><ToastProvider>{node}</ToastProvider></QueryClientProvider>);
const choose = async (name: string, value: string) => {
  const select = await screen.findByLabelText(`Category of ${name}`);
  await waitFor(() => expect(select).toBeEnabled());
  fireEvent.change(select, { target: { value } });
};

let payers: unknown[] = [];
beforeEach(() => {
  payers = [];
  vi.mocked(apiOperation).mockReset().mockImplementation(async (id) => (
    id === "list_categories_book_categories_get" ? { items: CATEGORIES }
      : id === "list_payers_book_payers_get" ? { items: payers, total: payers.length }
      : undefined
  ) as never);
});

describe("the rows of a file", () => {
  it("shows what nobody knows first, and one answer covers the payer", async () => {
    show(<BookRowTable rows={[row("a", "GROCER", { picture: "paid to Corner Shop" }), row("b", "XK", { category: "TO_CONFIRM", to_confirm: true })]} />);
    expect(screen.getByText("In the picture: paid to Corner Shop")).toBeInTheDocument();

    expect(within(screen.getByRole("region", { name: "Transactions" })).getAllByRole("listitem").map((item) => /GROCER|XK/.exec(item.textContent ?? "")?.[0])).toEqual(["XK", "GROCER"]);
    await choose("XK", "DINING");
    await waitFor(() => expect(said()).toEqual([{ about: "out XK", category: "DINING" }]));
    expect(within(screen.getByLabelText("Category of XK")).queryByText("Salary")).toBeNull();
  });

  it("changes one row only when asked, and always for a transfer between own accounts", async () => {
    show(<BookRowTable rows={[
      row("a", "GROCER"),
      row("b", "CARD", { category: "TRANSFER", transfer_with: { statement_id: "s2", account: "Citi 1234", on: "2026-01-21" } }),
    ]} />);

    expect(screen.getByRole("link", { name: /Citi 1234/ })).toHaveAttribute("href", "/statements/s2");
    await choose("CARD", "DINING");
    await waitFor(() => expect(said()).toHaveLength(1));
    fireEvent.click(screen.getByLabelText("Change one row only"));
    await choose("GROCER", "DINING");
    await waitFor(() => expect(said()).toEqual([
      { about: "event e-b", category: "DINING" },
      { about: "event e-a", category: "DINING" },
    ]));
  });

  it("says whether the person answered for this row or for its payer", () => {
    show(<BookRowTable rows={[row("a", "GROCER", { by_person: true }), row("b", "CHEQUE", { by_person: true, single: true })]} />);

    expect(screen.getByText("You said, for all from this payer")).toBeInTheDocument();
    expect(screen.getByText("You said, for this row")).toBeInTheDocument();
  });

  it("takes an answer back", async () => {
    show(<BookRowTable rows={[row("a", "GROCER", { by_person: true })]} />);

    await choose("GROCER", "take-back");
    await waitFor(() => expect(said()).toEqual([{ about: "out GROCER", category: null }]));
  });
});

describe("the money that nobody knows the purpose of", () => {
  it("is one line for each payer", async () => {
    payers = [{ payer: "out XK", text: "XK 4471", money_in: false, currency: "SGD", amount: "840.00", times: 21, last: "2026-02-10", category: "TO_CONFIRM", reason: "", by_person: false }];
    show(<PayersToConfirm />);

    expect(await screen.findByText("21 times, last on 2026-02-10")).toBeInTheDocument();
    await choose("XK 4471", "DINING");
    await waitFor(() => expect(said()).toEqual([{ about: "out XK", category: "DINING" }]));
  });

  it("is not there when everything is known", async () => {
    show(<PayersToConfirm />);

    await waitFor(() => expect(apiOperation).toHaveBeenCalled());
    expect(screen.queryByText("What was this money?")).toBeNull();
  });
});
