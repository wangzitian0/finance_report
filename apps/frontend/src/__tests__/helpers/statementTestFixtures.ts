import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React, { type ReactNode } from "react";
import { expect, vi } from "vitest";
import { ToastProvider } from "@/components/ui/Toast";
import type { apiOperation } from "@/lib/api";
import { LEDGER_DERIVED_QUERY_KEYS } from "@/lib/queryClient";
import { createInvalidationProbe } from "../fixtures/invalidationProbe";
import type { BankStatement, BankStatementTransaction, ListResponse, ManualValuationSnapshot, StatementRun } from "@/lib/types";

type ApiMock = ReturnType<typeof vi.mocked<typeof apiOperation>>;
type ReqArg = { path?: Record<string, unknown>; query?: Record<string, unknown>; body?: unknown; signal?: AbortSignal };

export const OP = {
  STMT: "get_statement_statements__statement_id__get",     RUNS: "list_statement_runs_statements__statement_id__runs_get",
  RUN_POST: "create_statement_run_statements__statement_id__runs_post",     SAY_ACCOUNT: "update_statement_statements__statement_id__patch", DEL_STMT: "delete_statement_statements__statement_id__delete",
  ACCTS: "list_accounts_accounts_get",   STMTS: "list_statements_statements_get", WF_STAT: "get_workflow_status_endpoint_workflow_status_get", WF_EVT: "list_workflow_events_endpoint_workflow_events_get",
  COV: "list_statement_coverage_statements_coverage_get",
  VAL_LIST: "list_manual_valuations_pricing_manual_valuations_get", VAL_POST: "create_manual_valuation_pricing_manual_valuations_post",
  SET_GET: "get_current_user_settings_users_me_settings_get",
  SET_PATCH: "patch_current_user_settings_users_me_settings_patch", LIN: "get_evidence_lineage_statements_evidence_lineage_get",
  BS: "balance_sheet_reports_balance_sheet_get", IS: "income_statement_reports_income_statement_get", CF: "cash_flow_reports_cash_flow_get",
  PORT_SUM: "get_portfolio_summary_portfolio_summary_get", PORT_HOLD: "get_holdings_portfolio_holdings_get",
} as const;

const q = (r?: HTMLElement) => (r ? within(r) : screen);
export const ren = render;
export const hasC = (fn: unknown, ...a: unknown[]) => expect(fn).toHaveBeenCalledWith(...a);
export const cN = (fn: unknown, n: number) => expect(fn).toHaveBeenCalledTimes(n);
export const hasCls = (el: Element | null, ...c: string[]) => expect(el).toHaveClass(...c);
export const noCls = (el: Element | null, ...c: string[]) => expect(el).not.toHaveClass(...c);
export const hasAttr = (el: Element | null, k: string, v?: string) => (v === undefined ? expect(el).toHaveAttribute(k) : expect(el).toHaveAttribute(k, v));
export const btn = (n: string | RegExp, r?: HTMLElement) => q(r).getByRole("button", { name: n });
export const fBtn = (n: string | RegExp, r?: HTMLElement) => q(r).findByRole("button", { name: n });
export const qBtn = (n: string | RegExp, r?: HTMLElement) => q(r).queryByRole("button", { name: n });
export const noBtn = (n: string | RegExp, r?: HTMLElement) => expect(qBtn(n, r)).toBeNull();
export const clk = (n: string | RegExp, r?: HTMLElement) => fireEvent.click(btn(n, r));
export const fClk = async (n: string | RegExp, r?: HTMLElement) => fireEvent.click(await fBtn(n, r));
export const chg = (l: string | RegExp, value: string, r?: HTMLElement) => fireEvent.change(q(r).getByLabelText(l), { target: { value } });
export const fChg = async (l: string | RegExp, value: string, r?: HTMLElement) => fireEvent.change(await q(r).findByLabelText(l), { target: { value } });
export const chgEl = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } });
export const lbl = (l: string | RegExp, r?: HTMLElement) => q(r).getByLabelText(l);
export const fLbl = (l: string | RegExp, r?: HTMLElement) => q(r).findByLabelText(l);
const qLbl = (l: string | RegExp, r?: HTMLElement) => q(r).queryByLabelText(l);
export const noLbl = (l: string | RegExp, r?: HTMLElement) => expect(qLbl(l, r)).toBeNull();
export const txt = (t: string | RegExp, r?: HTMLElement) => q(r).getByText(t);
export const fTxt = (t: string | RegExp, r?: HTMLElement) => q(r).findByText(t);
export const fAllTxt = (t: string | RegExp, r?: HTMLElement) => q(r).findAllByText(t);
export const tid = (id: string, r?: HTMLElement) => q(r).getByTestId(id);
export const fTid = (id: string, r?: HTMLElement) => q(r).findByTestId(id);
export const dlg = (n: string | RegExp) => screen.findByRole("dialog", { name: n });
export const noDlg = (n?: string | RegExp) => expect(n ? screen.queryByRole("dialog", { name: n }) : screen.queryByRole("dialog")).toBeNull();
export const alrt = (r?: HTMLElement) => q(r).getByRole("alert");
export const fAlrt = (r?: HTMLElement) => q(r).findByRole("alert");
const noAlrt = (r?: HTMLElement) => expect(q(r).queryByRole("alert")).toBeNull();
export const lnk = (n: string | RegExp, r?: HTMLElement) => q(r).getByRole("link", { name: n });
export const fLnk = (n: string | RegExp, r?: HTMLElement) => q(r).findByRole("link", { name: n });
const hasLnk = (n: string | RegExp, href: string, r?: HTMLElement) => expect(lnk(n, r)).toHaveAttribute("href", href);
const fHasLnk = async (n: string | RegExp, href: string, r?: HTMLElement) => expect(await fLnk(n, r)).toHaveAttribute("href", href);
const stRole = (r?: HTMLElement) => q(r).getByRole("status");
const box = (r?: HTMLElement) => q(r).getByRole("textbox");
export const has = (items: (string | RegExp)[], r?: HTMLElement) => { for (const x of items) expect(txt(x, r)).toBeInTheDocument(); };
export const see = async (t: string | RegExp, r?: HTMLElement) => expect(await fTxt(t, r)).toBeInTheDocument();
export const noTxt = (t: string | RegExp, r?: HTMLElement) => expect(q(r).queryByText(t)).toBeNull();
export const dis = (n: string | RegExp, r?: HTMLElement) => expect(btn(n, r)).toBeDisabled();
export const en = (n: string | RegExp, r?: HTMLElement) => expect(btn(n, r)).toBeEnabled();
export const wFor = waitFor;
const tick = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
export const callsOf = (api: ApiMock, op: string) => api.mock.calls.filter(([id]) => id === op);
export const cnt = (api: ApiMock, op: string) => callsOf(api, op).length;
const esc = () => fireEvent.keyDown(document, { key: "Escape" });
export const sub = (el: Element) => fireEvent.submit(el.closest("form")!);
export const selOpt = (el: HTMLElement, v: string) => userEvent.selectOptions(el, v);
export const wCall = (fn: unknown, ...args: unknown[]) => waitFor(() => expect(fn).toHaveBeenCalledWith(...args));
export const hasOp = (api: ApiMock, op: string, part: Record<string, unknown>) => expect(api).toHaveBeenCalledWith(op, expect.objectContaining(part));
export const wOp = (api: ApiMock, op: string, part: Record<string, unknown>) => waitFor(() => hasOp(api, op, part));
export const role = (r: string, n?: string | RegExp, c?: HTMLElement) => q(c).getByRole(r as never, n ? { name: n } : undefined);
const fRole = (r: string, n?: string | RegExp, c?: HTMLElement) => q(c).findByRole(r as never, n ? { name: n } : undefined);
const qRole = (r: string, n?: string | RegExp, c?: HTMLElement) => q(c).queryByRole(r as never, n ? { name: n } : undefined);
const noRole = (r: string, n?: string | RegExp, c?: HTMLElement) => expect(qRole(r, n, c)).toBeNull();
export const valIs = (el: HTMLElement, v: string) => expect(el).toHaveValue(v);
export const wValIs = (el: HTMLElement | (() => HTMLElement), v: string) => waitFor(() => valIs(typeof el === "function" ? el() : el, v));
export const txtIs = (el: HTMLElement, t: string | RegExp) => expect(el).toHaveTextContent(t);
export const eq = (a: unknown, b: unknown) => expect(a).toEqual(b);
export const mObj = (a: unknown, b: Record<string, unknown>) => expect(a).toMatchObject(b);
const wDis = (n: string | RegExp, r?: HTMLElement) => waitFor(() => dis(n, r));
export const wEn = (n: string | RegExp, r?: HTMLElement) => waitFor(() => en(n, r));
const wNoTxt = (t: string | RegExp, r?: HTMLElement) => waitFor(() => noTxt(t, r));
export const wCnt = (api: ApiMock, op: string, n: number) => waitFor(() => expect(cnt(api, op)).toBe(n));
export const wGt = (api: ApiMock, op: string, n: number) => waitFor(() => expect(cnt(api, op)).toBeGreaterThan(n));
export function deferred<T>() {
  let resolve!: (v: T) => void, reject!: (e?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
export function memStorage(): Storage {
  const s = new Map<string, string>();
  return {
    getItem: (k: string) => s.get(k) ?? null, setItem: (k: string, v: string) => { s.set(k, String(v)); },
    removeItem: (k: string) => { s.delete(k); }, clear: () => { s.clear(); },
    key: (i: number) => Array.from(s.keys())[i] ?? null, get length() { return s.size; },
  } as Storage;
}
function mockMM(matches = true) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true, writable: true,
    value: vi.fn().mockImplementation((media: string) => ({
      matches, media, addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(), onchange: null, dispatchEvent: vi.fn(),
    })),
  });
}

const acctList = (...pairs: [string, string][]) => ({ items: pairs.map(([id, name]) => ({ id, name, type: "ASSET", currency: "SGD", is_active: true })), total: pairs.length });

const mkTxn = (o: Record<string, unknown> = {}): BankStatementTransaction => ({
  id: "t1", statement_id: "s1", txn_date: "2026-01-10", description: "Coffee", amount: "3.50", direction: "OUT", currency: "SGD", to_confirm: false, created_at: "", updated_at: "", ...o,
}) as BankStatementTransaction;
const mkStmt = (o: Record<string, unknown> = {}): BankStatement & Record<string, unknown> => ({
  id: "s1", user_id: "u1", account_id: null, account_last4: null, file_path: "/tmp/s1.pdf", original_filename: "statement-jan.pdf", institution: "DBS", currency: "SGD",
  period_start: "2026-01-01", period_end: "2026-01-31", opening_balance: "1000", closing_balance: "1500", status: "parsed", balance_validated: true, balances: [{ currency: "SGD", opening_balance: "1000.00", closing_balance: "1500.00", rows_lead_to: "1400.00" }],
  validation_error: null, parsing_progress: 100, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", transactions: [], ...o,
}) as unknown as BankStatement & Record<string, unknown>;
const mkRun = (o: Partial<StatementRun> = {}): StatementRun => ({
  id: `run-${o.seq ?? 1}`, seq: 1, kind: "extract", state: "succeeded", actor_kind: "system", trigger: "upload", parent_run_id: null, hints: { keywords: [], note: null },
  model: null, prompt_template_version: null, prompt_digest: null, error_code: null, error_message: null, requested_at: "2026-01-05T08:00:00Z", started_at: "2026-01-05T08:00:01Z", finished_at: "2026-01-05T08:00:30Z", ...o,
});
export const mkUserRun = (o: Partial<StatementRun> = {}) => mkRun({ actor_kind: "user", trigger: "rerun", prompt_template_version: "1", prompt_digest: "d".repeat(64), ...o });
const mkSnap = (o: Record<string, unknown> = {}): ManualValuationSnapshot => ({
  id: "s1", user_id: "u1", component_type: "rsu", liquidity_class: "restricted", as_of_date: "2026-05-18", value: "12500.00", currency: "USD",
  source: "Acme RSU grant (grant-2026.pdf p3)", valuation_basis: "employer_grant_document", notes: null, provenance: "manual", created_at: "2026-05-18T00:00:00Z", updated_at: "2026-05-18T00:00:00Z", ...o,
}) as ManualValuationSnapshot;

const BASE_EV_FORM = { source_class: "property_statement" as const, value: "300000", currency: "SGD", as_of_date: "2026-01-01", valuation_basis: "market_appraisal" as const, source_label: "Condo appraisal", source_anchor: "", notes: "" };

export function mockStmtApi(api: ApiMock, opts: { stmt?: unknown | (() => unknown); runs?: StatementRun[] | (() => StatementRun[]); extra?: (op: string, req?: ReqArg) => Promise<unknown> | undefined } = {}) {
  const getS = () => (typeof opts.stmt === "function" ? (opts.stmt as () => unknown)() : (opts.stmt ?? mkStmt()));
  api.mockImplementation(((op: string, req?: ReqArg) => {
    const c = opts.extra?.(op, req);
    if (c !== undefined) return c as never;
    if (op === OP.STMT) return Promise.resolve(getS()) as never;
    if (op === OP.ACCTS) return Promise.resolve(acctList(["a1", "DBS Cash"], ["a2", "DBS Joint"])) as never;
    if (op === OP.RUNS) { const items = typeof opts.runs === "function" ? opts.runs() : (opts.runs ?? []); return Promise.resolve({ items, total: items.length }) as never; }
    return Promise.reject(new Error(`Unexpected operation ${op}`)) as never;
  }) as unknown as typeof apiOperation);
}
export function mockValApi(api: ApiMock, list: ListResponse<ManualValuationSnapshot> = { items: [], total: 0 }, post?: Promise<unknown>) {
  api.mockImplementation(((op: string) => (op === OP.VAL_LIST ? Promise.resolve(list) : op === OP.VAL_POST ? (post ?? Promise.resolve(mkSnap())) : Promise.reject(new Error(`Unexpected ${op}`))) as never) as unknown as typeof apiOperation);
}

export const mkFile = (name: string, type: string, sizeOrContent: string | number = "x") => new File([typeof sizeOrContent === "number" ? new Uint8Array(sizeOrContent) : sizeOrContent], name, { type });

export function setupRunApi(
  api: ApiMock,
  opts: { status?: string | (() => string); filename?: string; file_path?: string; validation_error?: string | null; active_run_kind?: string; runs: () => StatementRun[]; post?: (b: unknown) => Promise<unknown>; extra?: (op: string, req?: ReqArg) => Promise<unknown> | undefined },
) {
  const getStatus = () => (typeof opts.status === "function" ? opts.status() : opts.status) ?? "rejected";
  const getStmt = () => mkStmt({ status: getStatus(), original_filename: opts.filename ?? "statement-jan.pdf", opening_balance: 1000, closing_balance: 1500, ...("file_path" in opts ? { file_path: opts.file_path } : {}), ...("validation_error" in opts ? { validation_error: opts.validation_error } : {}), active_run_kind: opts.active_run_kind });
  mockStmtApi(api, {
    stmt: getStmt, runs: opts.runs,
    extra: (op, req) => {
      const e = opts.extra?.(op, req);
      if (e !== undefined) return e;
      if (op === OP.RUN_POST) return opts.post ? opts.post(req?.body) : Promise.resolve(mkUserRun({ seq: 9 }));
      return undefined;
    },
  });
}

const REV_STMT = mkStmt({
  original_filename: "statement.pdf", period_start: "2024-01-01", period_end: "2024-01-31",
  transactions: [mkTxn({ id: "txn-1", txn_date: "2024-01-03", description: "Salary", amount: "20.00", direction: "IN" })],
});
export const lowMoneyMock = () => ({ formatCurrencyLocale: (a: unknown, c: string) => `${c} ${String(a)}` });
const EV_FIX = { bad: ["abc", "0", "0.00", "-5", "-12500.50", "Infinity", "NaN", "1e3", "1,000", "  ", "12.34.56"], good: ["1", "0.01", "12500", "12500.50", " 300000 "], snaps: { items: [mkSnap(), mkSnap({ id: "s2", valuation_basis: null })], total: 2 } };
const AI_FIX = {
  journal: { items: [{ id: "e1", entry_date: "2026-04-01", memo: "Processing transfer", source_type: "system", confidence_tier: "LOW", status: "posted", lines: [{ id: "l1", account_id: "a1", direction: "DEBIT", amount: 10, currency: "SGD" }], created_at: "2026-04-01T00:00:00Z" }], total: 1 },
  setBase: { enable_ai_classification: false },
};
const UP_FIX = {
  k: "statement_model_v1", g: "google/gemini-3-flash-preview", q: "qwen/qwen-2.5-vl-7b-instruct:free",
  badLS: { getItem: () => { throw new Error("r"); }, setItem: () => { throw new Error("w"); }, removeItem: vi.fn(), clear: vi.fn(), key: vi.fn(), length: 0 },
  badFiles: [
    [undefined, "bad.exe", "application/octet-stream", "x", "Invalid file type: .exe. Allowed: PDF, CSV, PNG, or JPG"],
    [undefined, "big.pdf", "application/pdf", 10 * 1024 * 1024 + 1, "File exceeds 10MB limit"],
    ["statement", "d.csv", "text/csv", "a", "Invalid file type: .csv. Allowed: PDF, PNG, or JPG"],
    ["csv", "s.pdf", "application/pdf", "x", "Invalid file type: .pdf. Allowed: CSV"],
  ] as const,
};
const REV_FIX = {
  stmt: REV_STMT,
  previewCases: [["statement.pdf", "statements/statement.pdf", true], ["october.csv", "statements/october.csv", false], ["OCTOBER.CSV", "statements/OCTOBER.CSV", false]] as const,
};
const RUN_FIX = {
  activeMsg: "A run is already in progress for this statement. Wait for it to end, then run again.", changedMsg: "The statement changed. Reload the page.",
  invalidMsg: "The hints are not valid. Check the keywords and the note.", ctrlMsg: "Keywords and the note cannot contain control characters.",
  hbActive: [mkUserRun({ seq: 1, state: "failed", error_code: "heartbeat_lost", actor_kind: "system", trigger: "upload" }), mkUserRun({ seq: 2, state: "running", actor_kind: "system", trigger: "auto_retry", finished_at: null })],
  hbDone: [mkUserRun({ seq: 1, state: "failed", error_code: "heartbeat_lost", trigger: "upload" }), mkUserRun({ seq: 2, state: "failed", error_code: "heartbeat_lost" })],
  hbUploadFail: [mkUserRun({ seq: 1, state: "failed", error_code: "heartbeat_lost", trigger: "upload" }), mkUserRun({ seq: 2, state: "running", finished_at: null })],
  attempts: [mkUserRun({ seq: 1, actor_kind: "system", trigger: "upload", state: "failed", error_code: "extraction_error", error_message: "The parse failed." }), mkUserRun({ seq: 2, hints: { keywords: ["interest", "FX fee"], note: "Credits carry a CR suffix.\nYear is 2026." } })],
  badCtrl: ["\u0007", "\u0000", "\u200e\u0085"],
};
const REV_DATA = {
  bankStmt: { ...REV_STMT, original_filename: "bsb_001_straits_capital.pdf", institution: "Straits Capital", file_path: "", status: "approved", account_id: "a1" },
};
const UP_DATA = { invCat: "Please select or enter a category." };
const AI_DATA = { tiers: ["DETERMINISTIC", "TRUSTED", "HIGH", "MEDIUM", "LOW"] as const };
const EV_DATA = {
  empty: { source_class: "esop_rsu_plan" as const, value: "", currency: "SGD", as_of_date: "", valuation_basis: "" as const, source_label: "", source_anchor: "", notes: "" },
  blockers: ["missing_value", "missing_as_of_date", "missing_valuation_basis", "missing_source_label"],
  p1: { component_type: "rsu", value: "12500", currency: "SGD", source: "Acme RSU grant (grant-2026.pdf p3)", valuation_basis: "employer_grant_document", notes: null },
  p2: { component_type: "other_liability", valuation_basis: "bank_statement", source: "Acme RSU grant", currency: "USD", notes: "Quarterly review" },
  classes: ["esop_rsu_plan", "property_statement", "liability_statement"],
};
const AI_EXTRA = {
  setPatch: { enable_ai_classification: true }, setErrGet: { enable_ai_classification: true },
};
const RUN_EXTRA = {
  hintKw: "interest, FX fee\n  salary ,\n\n", hintNote: "  Credits carry a CR suffix.\n  Second line.\n",
  hintReq: { path: { statement_id: "s1" }, body: { kind: "extract", hints: { keywords: ["interest", "FX fee", "salary"], note: "  Credits carry a CR suffix.\n  Second line.\n" } } },
  wsReq: { body: { kind: "extract", hints: { keywords: [], note: null } } },
  u2028Req: { body: { kind: "extract", hints: { keywords: ["FX fee", "rent due"], note: "first\nsecond\nthird" } } },
  clsReq: { path: { statement_id: "s1" }, body: { kind: "classify", hints: { keywords: [], note: null } } },
  extReq: { body: { kind: "extract", hints: { keywords: ["interest"] } } }, rejReq: { body: { notes: "first\nsecond\nthird" } },
  s1Fail: [mkUserRun({ seq: 1, state: "failed", error_code: "extraction_error" })], reqRun: [mkUserRun({ seq: 1, state: "requested", started_at: null, finished_at: null })],
  clsRunning: [mkUserRun({ seq: 1, kind: "classify", state: "running", finished_at: null })],
};

export const navS1Mock = () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), useParams: () => ({ id: "s1" }), useSearchParams: () => new URLSearchParams() });
export const apiDlMock = () => Promise.resolve({ blob: new Blob(["%PDF"]), filename: "f.pdf" });
const RUN_TBL = {
  normCases: [["", "   ", { body: { kind: "extract", hints: { keywords: [], note: null } } }], ["FX\u2028fee, rent\u2029due", "first\u2028second\u2029third", { body: { kind: "extract", hints: { keywords: ["FX fee", "rent due"], note: "first\nsecond\nthird" } } }]] as const,
  clsChoices: [["parsed", "statement-jan.CSV", true, { body: { kind: "classify", hints: { keywords: [], note: null } } }], ["rejected", "statement-jan.csv", false, { body: { kind: "extract" } }]] as const,
  errMsg: { active: "The statement has an active run.", changed: "The statement changed.", unproc: "unprocessable" },
  invKeys: [["statement-runs", "s1"]], att2Kw: ["interest", "FX fee"], att1Has: ["System · Upload", "Failed", "Error: extraction_error", "No hints"], att2Has: ["Attempt 2", "User · Rerun", "Succeeded"],
};
const REV_TBL = {
  wb: "statement-side-by-side-workbench",
};
const UP_TBL = { dzCls: "border-[var(--accent)]", csvMsg: "CSV files are parsed directly", selAi: "Please select an AI model", noFile: "Please select a file", dzPrompt: /drop files here/i, bankLbl: /bank \/ institution/i, aiLbl: /ai model/i, upOp: "upload_statement_statements_post" };
const EV_TBL = { miss: [["Valuation basis", "Valuation basis is required"], ["As-of date", "As-of date is required"]] as const, okRes: { errors: {}, blockers: [] } };
export const EV = { ...EV_FIX, ...EV_DATA, ...EV_TBL, base: BASE_EV_FORM, panel: "recent-evidence-panel", badge: "manual-trusted-badge", srcTxt: "Acme RSU grant (grant-2026.pdf p3)", saveErr: "Failed to save evidence: save failed", none: "No evidence recorded yet.", save: "Save evidence", sc: "Source class", val: "Value / amount", anc: "Source anchor (optional)", blk: "evidence-readiness-blocker", emp: /employer grant document/i };
export const AI = { ...AI_FIX, ...AI_DATA, ...AI_EXTRA, clsLbl: "Enable AI classification", saveBtn: /Save changes/i, setErrMsg: "settings unavailable" };
export const UP = { ...UP_FIX, ...UP_DATA, ...UP_TBL, warns: { r: `[Storage] Failed to read ${UP_FIX.k}:`, w: `[Storage] Failed to write ${UP_FIX.k}:`, rm: `[Storage] Failed to remove ${UP_FIX.k}:` }, pdf: (n = "s.pdf") => mkFile(n, "application/pdf"), csv: (n = "statement.csv", c = "a,b") => mkFile(n, "text/csv", c), png: (n = "statement.png") => mkFile(n, "image/png") };
export const REV = { ...REV_FIX, ...REV_DATA, ...REV_TBL, backAtt: /Back to Needs Confirmation/i, attUrl: "/audit?tab=needs-you", lStmt: "Loading statement", fStmt: "Failed to load statement", acctLbl: "Account of this file", pdfH: "PDF Preview" };
export const RUN = { ...RUN_FIX, ...RUN_EXTRA, ...RUN_TBL, panel: "run-again-panel", attemptsId: "parsing-attempts", stopped: "Auto-refresh Stopped", activeTxt: /A run is in progress/, tooManyKw: "Use at most 20 keywords.", kwLen: "Each keyword has at most 64 characters.", clsOk: "Classification started", parseOk: "Parsing started", t0: "2026-01-01T00:00:00Z", t530: "2026-01-01T00:05:30Z", t701: "2026-01-01T00:07:01Z", pa1: "parsing-attempt-1", pa2: "parsing-attempt-2", kwLst: "Keywords of attempt 2" };
export const T = {
  ren, clk, fClk, chg, fChg, chgEl, see, has, noTxt, dis, en, wFor, tick, cnt, callsOf, dlg, noDlg, box, alrt, fAlrt, noAlrt, tid, fTid, txt, fTxt, fAllTxt, lbl, fLbl, noLbl, btn, fBtn, noBtn, lnk, hasLnk, fHasLnk, stRole, role, fRole, noRole, eq, mObj, txtIs, valIs, wValIs, wDis, wEn, wNoTxt, wCnt, wGt, wCall, hasOp, wOp, hasC, cN, hasCls, noCls, hasAttr, esc, sub, selOpt, deferred, memStorage, mockMM
};

export function runMount(api: ApiMock, opts: Parameters<typeof setupRunApi>[1], ui: React.ReactElement) { api.mockReset(); setupRunApi(api, opts); return render(ui); }
export const aiSetApi = (api: ApiMock, mode: "ok" | "fail") => {
  api.mockImplementation((async (op: string) => { if (op === OP.SET_GET) return mode === "ok" ? AI.setBase : AI.setErrGet; if (mode === "ok") return AI.setPatch; throw new Error("update failed"); }) as never);
};
export const evCls2Fields = [["Source class", "liability_statement"], ["Currency", "usd"], ["Notes (optional)", "Quarterly review"]] as const;
export const len = (a: unknown, n: number) => expect(a).toHaveLength(n);
export const gt = (a: number, n: number) => expect(a).toBeGreaterThan(n);
export const inDoc = (el: unknown) => expect(el).toBeInTheDocument();
export const isNull = (el: unknown) => expect(el).toBeNull();
export const chk = (el: unknown, b = true) => (b ? expect(el).toBeChecked() : expect(el).not.toBeChecked());
export function renProbe(flow: string, ui: React.ReactElement, ids?: string[]) { const probe = createInvalidationProbe(flow as never, ids); return { probe, ...render(React.createElement(probe.wrapper, null, ui)) }; }

export const runErrCases = (ApiErr: new (m: string, s: number, k: string, r?: null, d?: never) => Error) => [
  ["409 active run", () => new ApiErr(RUN.errMsg.active, 409, "conflict", null, { active_run_id: "run-active" } as never), RUN.activeMsg],
  ["409 changed", () => new ApiErr(RUN.errMsg.changed, 409, "conflict", null, { error_id: "conflict" } as never), RUN.changedMsg],
  ["422 hints", () => new ApiErr(JSON.stringify({ detail: [{ input: ["SECRET-KEYWORD"] }] }), 422, "validation_error"), RUN.invalidMsg],
] as const;

const runHbOpts = (fin: () => boolean, up = false) => ({ status: () => (fin() ? "rejected" : "parsing"), runs: () => (fin() ? RUN.hbDone : up ? RUN.hbUploadFail : RUN.hbActive) });
const runPollOpts = (st: () => StatementRun["state"]) => ({ runs: () => [mkUserRun({ seq: 1, state: st(), finished_at: st() === "running" ? null : "2026-01-05T08:01:00Z" })] });
const kws = (n: number, l = 5) => Array.from({ length: n }, (_, i) => `${i}`.padEnd(l, "k")).join(", ");
export function evFill(v = "12500", s = "Acme RSU grant") { chg("Value / amount", v); chg("Source label", s); }
const checkCallsNoSecret = (calls: unknown[][], secret: string) => { for (const c of calls) expect(JSON.stringify(c[1] ?? {})).not.toContain(secret); };
export const aborted = (s?: AbortSignal) => expect(s?.aborted).toBe(true);
const checkInvKeys = (inv: { mock: { calls: unknown[][] } }, keys: readonly (readonly unknown[])[]) => {
  const ks = inv.mock.calls.map((c) => JSON.stringify((c[0] as { queryKey?: unknown } | undefined)?.queryKey));
  for (const k of [...keys, ...LEDGER_DERIVED_QUERY_KEYS]) expect(ks).toContain(JSON.stringify(k));
};
const listIds = (root: HTMLElement, prefix: string) => within(root).getAllByRole("listitem").map((i) => i.dataset.testid).filter((d) => d?.startsWith(prefix));
const listTxts = (root: HTMLElement, name: string) => within(within(root).getByRole("list", { name })).getAllByRole("listitem").map((c) => c.textContent);
export const runCls409 = (ApiErr: new (m: string, s: number, k: string, r?: null, d?: never) => Error, reply: () => () => Promise<unknown>) => ({ status: "parsed", runs: () => [mkUserRun({ seq: 1 })], post: () => reply()() });
export const err409 = (ApiErr: new (m: string, s: number, k: string, r?: null, d?: never) => Error, msg: string, d: Record<string, unknown>) => () => Promise.reject(new ApiErr(msg, 409, "conflict", null, d as never));
export const err422 = (ApiErr: new (m: string, s: number, k: string, r?: null, d?: never) => Error, msg: string, d: Record<string, unknown>) => () => Promise.reject(new ApiErr(msg, 422, "validation_error", null, d as never));
export const revTitleOk = (fn1: (s: Record<string, unknown>) => string) => {
  expect(fn1({ original_filename: "", institution: "DBS", period_start: "2026-01-01", period_end: "2026-01-31" })).toBe("DBS (2026-01-01 – 2026-01-31)");
};

export async function runVerifyAttempts(api: ApiMock, ui: React.ReactElement) {
  runMount(api, { runs: () => RUN.attempts }, ui);
  eq(listIds(await fTid(RUN.attemptsId), "parsing-attempt-"), [RUN.pa2, RUN.pa1]);
  const s2 = tid(RUN.pa2); has(RUN.att2Has, s2); eq(listTxts(s2, RUN.kwLst), RUN.att2Kw);
  txtIs(within(s2).getByText(/Note: Credits carry a CR suffix\./), "Year is 2026."); has(RUN.att1Has, tid(RUN.pa1));
}
export async function runHintChecks(api: ApiMock, ui: React.ReactElement, kw: () => HTMLElement, note: () => HTMLElement, post: (k: string, n: string) => void) {
  const inv = vi.spyOn(QueryClient.prototype, "invalidateQueries");
  try {
    const v = runMount(api, { runs: () => RUN.s1Fail }, ui);
    await fTid(RUN.panel); await wGt(api, OP.STMT, 0); const b = [OP.STMT, OP.RUNS].map((op) => cnt(api, op)); inv.mockClear();
    post(RUN.hintKw, RUN.hintNote); await wCnt(api, OP.RUN_POST, 1); eq(callsOf(api, OP.RUN_POST)[0][1], RUN.hintReq);
    await wValIs(kw, ""); valIs(note(), ""); for (const [i, op] of [OP.STMT, OP.RUNS].entries()) await wGt(api, op, b[i]);
    checkInvKeys(inv, RUN.invKeys); v.unmount();
  } finally { inv.mockRestore(); }
  runMount(api, { runs: () => [] }, ui); await fTid(RUN.panel);
  for (const [i, [k, n, req]] of RUN.normCases.entries()) { post(k, n); await wCnt(api, OP.RUN_POST, i + 1); mObj(callsOf(api, OP.RUN_POST)[i][1], req); }
}
export async function runPollCases(api: ApiMock, ui: React.ReactElement) {
  const v0 = runMount(api, { runs: () => RUN.reqRun }, ui); await see(RUN.activeTxt); dis("Run again"); v0.unmount();
  vi.useFakeTimers({ shouldAdvanceTime: true }); const setT = (t: string) => vi.setSystemTime(new Date(t)); setT(RUN.t0);
  let fin = false; const v1 = runMount(api, runHbOpts(() => fin), ui);
  inDoc(within(await fTid(RUN.attemptsId)).getByText("Error: heartbeat_lost")); inDoc(within(tid(RUN.pa2)).getByText("Running")); eq(cnt(api, OP.RUN_POST), 0);
  setT(RUN.t530); await tick(3100); noTxt(RUN.stopped); setT(RUN.t701); await tick(3100); await see(RUN.stopped); dis("Run again"); v1.unmount();
  let st: StatementRun["state"] = "running"; const v2 = runMount(api, runPollOpts(() => st), ui); await see(RUN.activeTxt);
  const ca = cnt(api, OP.RUNS); st = "succeeded"; await tick(3100); await wEn("Run again"); gt(cnt(api, OP.RUNS), ca);
  const ce = cnt(api, OP.RUNS); await tick(9000); eq(cnt(api, OP.RUNS), ce); v2.unmount();
  fin = false; runMount(api, runHbOpts(() => fin, true), ui); await see(/Parsing in progress/);
  fin = true; await tick(3100); await see("This file could not be read"); await wEn("Run again"); clk("Run again"); await wCnt(api, OP.RUN_POST, 1);
}
export async function runCtrlChecks(api: ApiMock, ui: React.ReactElement, kw: () => HTMLElement, note: () => HTMLElement) {
  runMount(api, { runs: () => [] }, ui); await fTid(RUN.panel); hasAttr(note(), "maxlength", "500");
  chgEl(kw(), kws(20, 64)); en("Run again"); chgEl(kw(), kws(21)); dis("Run again"); txtIs(alrt(), RUN.tooManyKw);
  chgEl(kw(), kws(1, 65)); txtIs(alrt(), RUN.kwLen);
  for (const b of RUN.badCtrl) { chgEl(kw(), `interest, bad${b}word`); dis("Run again"); txtIs(alrt(), RUN.ctrlMsg); }
  chgEl(kw(), "می\u200cخواهم"); for (const b of ["\u0007", "\r"]) { chgEl(note(), `first${b}second`); dis("Run again"); }
  chgEl(note(), "a\u200db\n\twith tab"); en("Run again"); noAlrt();
}
export async function runBooksChecks(api: ApiMock, ui: React.ReactElement, cdlg: React.ReactElement) {
  const { rerender, unmount } = ren(React.cloneElement(cdlg, { input: { label: "Reason", maxLength: 12 } }));
  hasAttr(box(), "maxlength", "12"); rerender(React.cloneElement(cdlg, { input: { label: "Reason" } })); expect(box()).not.toHaveAttribute("maxlength"); unmount();
  runMount(api, { status: "approved", runs: () => [mkUserRun({ seq: 1 })] }, ui); await fTid(RUN.attemptsId); await fTid(RUN.panel); noBtn("Retry Parse");  // A file in the books can be read again.
}
export async function upErrStorageChecks(ui: React.ReactElement, up: ReturnType<typeof vi.fn>, tr: ReturnType<typeof vi.fn>, evFailed: string, put: (f: File | File[], k?: string) => Promise<void>) {
  up.mockRejectedValueOnce(new Error("Server Error")); ren(ui); await put(UP.pdf()); clk(/upload & parse/i);
  await see("Server Error"); hasC(tr, evFailed, expect.objectContaining({ error_category: "error" })); checkCallsNoSecret(tr.mock.calls, "Server Error");
}
export async function evPanelMobileFlow(api: ApiMock, mv: (l?: Parameters<typeof mockValApi>[1], p?: Promise<unknown>) => void, G: (o?: Record<string, unknown>) => React.ReactElement, scCfg: { value: string }[], vbo: unknown[]) {
  mockMM(); mv(EV.snaps); const v1 = ren(G({ initialSourceClass: "liability_statement" }));
  txtIs(tid(EV.badge), "Manual-trusted"); valIs(lbl(EV.sc), "liability_statement"); inDoc(role("form", "Guided evidence form")); expect(lbl(EV.val)).toBeVisible();
  const p = await fTid(EV.panel); await within(p).findAllByText(EV.srcTxt); gt(within(p).getAllByText("Manual-trusted").length, 0);
  inDoc(within(p).getByText(EV.emp)); len(within(p).getAllByText(/·/), 1); v1.unmount();
  Object.defineProperty(window, "matchMedia", { configurable: true, writable: true, value: undefined });
  mv(); ren(G({ initialSourceClass: "unknown_class" })); valIs(lbl(EV.sc), "esop_rsu_plan"); await see(EV.none); eq(scCfg.map((c) => c.value), EV.classes); len(vbo, 7);
}
export async function upCsvBatchFlow(renderWithCb: (cb: () => void) => void, up: ReturnType<typeof vi.fn>, tr: ReturnType<typeof vi.fn>, vec: { status: unknown; transactions: unknown }, ev: { start: string; ok: string }, put: (f: File | File[]) => Promise<void>) {
  eq([vec.status, vec.transactions], ["parsing", []]); up.mockResolvedValue(vec); const onDone = vi.fn(); renderWithCb(onDone);
  clk(/upload & parse/i); await see(UP.noFile); await put(UP.csv()); noLbl(UP.aiLbl); inDoc(txt(UP.csvMsg));
  clk(/upload & parse/i); await wCall(up, UP.upOp, { body: expect.any(FormData) }); isNull((up.mock.calls[0]?.[1].body as FormData).get("model")); cN(onDone, 1);
  const dz = txt(UP.dzPrompt).closest(".card")!; fireEvent.dragOver(dz); hasCls(dz, UP.dzCls); fireEvent.dragLeave(dz); noCls(dz, UP.dzCls);
  fireEvent.drop(dz, { dataTransfer: { files: [UP.png()] } }); await see("statement.png"); up.mockClear(); tr.mockClear();
  await put(UP.pdf("secret.pdf")); clk(/upload & parse/i);
  await wCall(tr, ev.ok, expect.objectContaining({ is_csv: false })); hasC(tr, ev.start, expect.objectContaining({ is_csv: false })); checkCallsNoSecret(tr.mock.calls, "secret.pdf");
  up.mockClear(); await put([UP.csv("oct.csv", "x"), UP.csv("nov.csv", "x")]); clk(/upload & parse/i); await wFor(() => cN(up, 2));
}
