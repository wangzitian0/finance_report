import { readdirSync, readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import type { Schemas } from "@/lib/api-schema";
import type { ListResponse } from "@/lib/types";
const srcRoot = resolve(__dirname, "..");
const read = (rel: string) => readFileSync(resolve(srcRoot, rel), "utf8");
it("AC25.3.1 AC25.3.2 ListResponse SSOT, OpenAPI keys, alias cleanup, and single fetch boundary", () => {
  const empty = { items: [], total: 0 };
  const acct: Schemas["ListResponse_AccountResponse_"] = empty;
  const asEnv: ListResponse<Schemas["AccountResponse"]> = acct;
  const back: Schemas["ListResponse_AccountResponse_"] = asEnv;
  const wrappers: ListResponse<unknown>[] = [
    acct,
    empty satisfies Schemas["ListResponse_JournalEntryResponse_"],
    empty satisfies Schemas["ListResponse_BankStatementListItemResponse_"],
    empty satisfies Schemas["ListResponse_BankTransactionSummary_"],
    empty satisfies Schemas["ListResponse_ReconciliationMatchResponse_"],
    empty satisfies Schemas["ListResponse_ManualValuationSnapshotResponse_"],
    empty satisfies Schemas["ListResponse_ProcessingPendingItem_"],
  ];
  expect([back.total, wrappers.length]).toEqual([0, 7]);
  const types = read("lib/types.ts");
  expect(
    types.match(/items:\s*[A-Za-z0-9_]+\[\];\s*\n\s*total:\s*number;/g),
  ).toHaveLength(1);
  expect(types).toContain("export interface ListResponse<T> {");
  for (const x of [
    "MONEY_VALUE_CONTRACT",
    "AccountListResponse",
    "JournalEntryListResponse",
    "BankStatementListResponse",
    "UnmatchedTransactionsResponse",
    "ReconciliationMatchListResponse",
    "ManualValuationSnapshotListResponse",
    "ProcessingPendingListResponse",
    "BankStatementTransactionSummary",
    "ChatMetadata",
    "PriceUpdateResponse",
    "PingState =",
    "export function summarizeTraceabilityAppendix",
  ])
    expect(types).not.toContain(x);
  expect(read("lib/api-schema.ts")).not.toContain("export type Paths");
  const keys: (
    | Schemas[
        | "AccountResponse"
        | "JournalEntryResponse"
        | "BalanceSheetResponse"
        | "IncomeStatementResponse"
        | "CashFlowResponse"
        | "BankStatementResponse"
        | "BankStatementListItemResponse"]
    | null
  )[] = Array(7).fill(null);
  expect(keys).toHaveLength(7);
  const files: string[] = [];
  const walk = (p: string) =>
    statSync(p).isDirectory()
      ? readdirSync(p).forEach((e) => walk(resolve(p, e)))
      : /\.(ts|tsx)$/.test(p) &&
        !/\.test\.(ts|tsx)$/.test(p) &&
        !p.endsWith("/lib/api.ts") &&
        files.push(p);
  walk(srcRoot);
  const raw = /(?<![A-Za-z0-9_.])fetch\(/;
  expect(
    files
      .filter((f) => raw.test(readFileSync(f, "utf8")))
      .map((f) => f.slice(srcRoot.length + 1)),
  ).toEqual([]);
  expect(
    read("lib/api.ts").match(new RegExp(raw.source, "g")) ?? [],
  ).toHaveLength(1);
});
// AC-meta.fe-contract-types.1 AC-meta.fe-contract-types.2
