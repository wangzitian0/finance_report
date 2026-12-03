// @vitest-environment node
import { readdirSync, readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";
import { expect, expectTypeOf, it } from "vitest";
import { apiOperation } from "@/lib/api";
import type { Schemas } from "@/lib/api-schema";
import type { DecimalValue, ListResponse } from "@/lib/types";

const srcRoot = resolve(__dirname, "..");
const read = (rel: string) => readFileSync(resolve(srcRoot, rel), "utf8");

// Compile-time type contract check (#1004, AC-meta.public-boundary.3, AC12.28.3); never invoked at runtime.
export function _compileTimeOpenApiContracts(): void {
  void apiOperation("health_health_get");
  void apiOperation("delete_account_accounts__account_id__delete", {
    path: { account_id: "account-id" },
  });
  // @ts-expect-error required OpenAPI path input cannot be omitted
  void apiOperation("delete_account_accounts__account_id__delete");
  // @ts-expect-error required OpenAPI request body cannot be omitted
  void apiOperation("create_account_accounts_post");
}

it("AC25.3.1 AC25.3.2 AC-meta.public-boundary.3 AC12.28.3 ListResponse SSOT, OpenAPI types, and single fetch boundary", () => {
  expectTypeOf<
    Schemas["ListResponse_AccountResponse_"]
  >().toEqualTypeOf<ListResponse<Schemas["AccountResponse"]>>();
  expectTypeOf<
    Schemas["ListResponse_JournalEntryResponse_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<
    Schemas["ListResponse_BankStatementListItemResponse_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<
    Schemas["ListResponse_BankTransactionSummary_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<
    Schemas["ListResponse_ReconciliationMatchResponse_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<
    Schemas["ListResponse_ManualValuationSnapshotResponse_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<
    Schemas["ListResponse_ProcessingPendingItem_"]
  >().toExtend<ListResponse<unknown>>();
  expectTypeOf<Schemas["ReconciliationMatchBatchResponse"]>().toMatchObjectType<{
    approved_count: number;
    rejected_count: number;
    journal_entries_reconciled: number;
  }>();

  const types = read("lib/types.ts");
  expect(
    types.match(/items:\s*[A-Za-z0-9_]+\[\];\s*\n\s*total:\s*number;/g),
  ).toHaveLength(1);
  expect(types).toContain("export interface ListResponse<T> {");
  expect(read("lib/api-schema.ts")).not.toContain("export type Paths");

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

it("AC-ledger.8.2 keeps DecimalValue and frontend money contracts Decimal-serializable", () => {
  expectTypeOf<DecimalValue>().toEqualTypeOf<string>();
  const typesSource = read("lib/types.ts");
  const forbiddenBareNumberFields = [
    "balance?: number",
    "amount: number",
    "total_amount?: number",
    "total_amount: number",
    "opening_balance?: number",
    "closing_balance?: number",
  ];
  for (const field of forbiddenBareNumberFields) {
    expect(typesSource).not.toContain(field);
  }
  expect(typesSource).toContain("export type DecimalValue = string;");
  expect(typesSource).not.toContain(
    "export type DecimalValue = string | number;",
  );

  const moneyFieldNames = [
    "amount",
    "balance",
    "cost",
    "credit",
    "debit",
    "fairValue",
    "fee",
    "gain",
    "income",
    "marketValue",
    "price",
    "total",
    "value",
  ];
  const forbiddenPattern = new RegExp(
    `\\b(?:[A-Za-z0-9_]*_)?(?:${moneyFieldNames.join("|")})(?:_[A-Za-z0-9_]+)?\\??\\s*:\\s*(?:number\\s*\\|\\s*string|string\\s*\\|\\s*number)`,
    "i",
  );
  const files: string[] = [];
  const walk = (p: string) =>
    statSync(p).isDirectory()
      ? readdirSync(p).forEach((e) => walk(resolve(p, e)))
      : /\.(ts|tsx)$/.test(p) && !/\.test\.(ts|tsx)$/.test(p) && files.push(p);
  walk(resolve(srcRoot, "app"));
  walk(resolve(srcRoot, "components"));
  const offenders = files
    .filter((file) => forbiddenPattern.test(readFileSync(file, "utf8")))
    .map((file) => file.replace(srcRoot + "/", ""));
  expect(offenders).toEqual([]);
});
// AC-meta.fe-contract-types.1 AC-meta.fe-contract-types.2 AC-meta.fe-http-client.23 AC12.28.3
