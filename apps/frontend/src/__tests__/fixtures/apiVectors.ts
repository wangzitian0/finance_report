import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { Schemas } from "@/lib/api-schema";
import type {
  BalanceSheetResponse,
  BankStatement,
} from "@/lib/types";
const here = dirname(fileURLToPath(import.meta.url));
const commonRoot = resolve(here, "../../../../../common");
type VectorEndpoint = {
  method: string;
  fe_path: string;
  response_model: string;
  response: unknown;
};
type VectorFile = { endpoints: Record<string, VectorEndpoint | undefined> };
function loadEndpointResponse(pkg: string, endpoint: string): unknown {
  const path = resolve(commonRoot, pkg, "conformance", "vectors.json");
  const file = JSON.parse(readFileSync(path, "utf-8")) as VectorFile;
  const entry = file.endpoints[endpoint];
  if (!entry) {
    throw new Error(
      `endpoint '${endpoint}' is missing from common/${pkg}/conformance/vectors.json — ` +
        "regenerate via python -m common.platform.api_response_vectors",
    );
  }
  return structuredClone(entry.response);
}
export function balanceSheetVector(): BalanceSheetResponse {
  return loadEndpointResponse(
    "reporting",
    "balance_sheet",
  ) as BalanceSheetResponse;
}
export function accountsListVector(): Schemas["ListResponse_AccountResponse_"] {
  return loadEndpointResponse("ledger", "accounts_list") as Schemas["ListResponse_AccountResponse_"];
}
export function statementUploadAcceptedVector(): BankStatement {
  return loadEndpointResponse(
    "extraction",
    "statement_upload_accepted",
  ) as BankStatement;
}
export function statementParsedVector(): BankStatement {
  return loadEndpointResponse(
    "extraction",
    "statement_parsed",
  ) as BankStatement;
}
