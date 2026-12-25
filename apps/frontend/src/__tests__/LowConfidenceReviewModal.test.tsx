import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LowConfidenceReviewModal } from "@/components/statements/StatementReview";
import { PENDING_CHAT_PROMPT_KEY } from "@/lib/advisor/chatStorage";
import * as F from "./helpers/statementTestFixtures";

const push = vi.fn(), api = vi.fn(), toast = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/api", () => ({ apiOperation: (...a: unknown[]) => api(...a) }));
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast: toast }) }));
vi.mock("@/lib/audit/money", async () => (await import("./helpers/statementTestFixtures")).lowMoneyMock());

const L = F.LOW, { clk, cN, has, hasC, noDlg, ren, selOpt, sub, txt, txtIs, valIs } = F;
const M = (o: Record<string, unknown> = {}) => <LowConfidenceReviewModal isOpen onClose={vi.fn()} transaction={L.txn} {...o} />;
const sel = () => F.lbl(L.cat) as HTMLSelectElement;

describe("LowConfidenceReviewModal", () => {
  beforeEach(() => { vi.clearAllMocks(); api.mockReset(); sessionStorage.clear(); });

  it("states & badges", () => {
    const { rerender } = ren(M({ isOpen: false })); noDlg(); rerender(M({ transaction: null })); noDlg();
    for (const [p, t] of L.states) { rerender(M(p)); has([...t]); }
    rerender(M({ transaction: L.unratedTxn }));
    const b = txt("Not rated"); F.hasCls(b, "badge", "badge-muted"); F.noCls(b, "badge-warning"); F.noTxt(/^low$/i);
  });

  it("corrections & errors", async () => {
    api.mockResolvedValueOnce({ id: "c1" }).mockRejectedValueOnce(new Error(L.dbErr));
    const onClose = vi.fn(), onSuccess = vi.fn(); ren(M({ onClose, onSuccess }));
    clk("Dining"); valIs(sel(), "DINING"); await selOpt(sel(), "TRANSPORT"); valIs(sel(), "TRANSPORT");
    clk("Dining"); clk(L.save); await F.wCall(api, F.OP.CORR, L.corrReq);
    hasC(toast, L.ok, "success"); cN(onSuccess, 1); cN(onClose, 1);
    await F.wEn(L.save); clk(L.save); await F.wFor(() => txtIs(F.alrt(), L.dbErr)); hasC(toast, L.dbErr, "error");
    await F.wEn(L.save); await selOpt(sel(), ""); sub(sel()); txtIs(await F.fAlrt(), L.emptyErr); cN(api, 2);
  });

  it("books a card repayment on the card that the person names", async () => {
    const accounts = [["card-1", "Citi Card", "SGD"], ["card-2", "Amex Dollar", "USD"]].map(([id, name, currency]) => ({ id, name, currency }));
    api.mockImplementation(async (operation: string) => (operation === "list_accounts_accounts_get" ? { items: accounts, total: 2 } : { id: "e1" }));
    const onSuccess = vi.fn(); ren(M({ onSuccess }));
    await selOpt(sel(), "CARD_REPAYMENT");
    const card = await screen.findByLabelText("Which card (optional)") as HTMLSelectElement;
    expect([...card.options].map((option) => option.text)).toEqual(["Find it from my other statements", "Citi Card"]);

    await selOpt(card, "card-1"); clk(L.save); await F.wFor(() => cN(onSuccess, 1));

    expect(api).toHaveBeenCalledWith("submit_unmatched_reviewed_disposition_reconciliation_unmatched__txn_id__reviewed_dispositions_post", {
      path: { txn_id: "txn-123" },
      body: { intent: "card_repayment", counter_account_id: "card-1", rationale: "Statement review" },
    });
    expect(api).not.toHaveBeenCalledWith(F.OP.CORR, expect.anything());
    // No card named: the books look for it.
    await F.wEn(L.save); await selOpt(card, ""); clk(L.save); await F.wFor(() => cN(onSuccess, 2));
    expect(api).toHaveBeenCalledWith(F.OP.CORR, { body: { transaction_id: "txn-123", corrected_category: "CARD_REPAYMENT" } });
  });

  it("in-flight, Ask AI, Escape, IN chips", () => F.lowModalCloseFlow(api as never, toast, push, M, PENDING_CHAT_PROMPT_KEY));
});
