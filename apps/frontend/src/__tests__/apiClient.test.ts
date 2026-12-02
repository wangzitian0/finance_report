import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  API_URL,
  ApiError,
  apiOperation,
  apiOperationDownload,
  apiOperationStream,
  apiOperationUpload,
  resetRedirectGuard,
} from "@/lib/api";
import { MAX_PAGES, MAX_PAGE_LIMIT, apiOperationAllPages } from "@/lib/apiPages";
import * as X from "./helpers/shellTestFixtures";

type Parameter = { name: string; in: string; schema?: { maximum?: number } };
const openapi = JSON.parse(
  readFileSync(
    resolve(dirname(fileURLToPath(import.meta.url)), "../../openapi.json"),
    "utf-8",
  ),
) as {
  paths: Record<string, Record<string, { parameters?: Parameter[] }>>;
};

const stubStructuredFetch = (status: number, body: unknown) =>
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: status >= 200 && status < 300,
      status,
      text: () =>
        Promise.resolve(
          typeof body === "string" ? body : JSON.stringify(body),
        ),
      json: () => Promise.resolve(body),
      headers: { get: () => null },
    }),
  );

function pagedFetch(rows: number, withTotal: boolean) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    const limit = Number(url.searchParams.get("limit"));
    const offset = Number(url.searchParams.get("offset"));
    const items = Array.from(
      { length: Math.max(0, Math.min(limit, rows - offset)) },
      (_, i) => ({ n: offset + i }),
    );
    const body = withTotal ? { items, total: rows } : { items };
    return {
      ok: true,
      status: 200,
      json: async () => body,
      text: async () => JSON.stringify(body),
      headers: { get: () => null },
    };
  });
}

const res = (b: unknown, ct?: string, h?: Record<string, string>, s = 200) => {
  const hd = new Headers(h);
  if (ct) hd.set("Content-Type", ct);
  return new Response(ct ? JSON.stringify(b) : String(b), {
    headers: hd,
    status: s,
  });
};

const load = async (e: "production" | "test") => {
  vi.stubEnv("NODE_ENV", e);
  vi.resetModules();
  return import("@/lib/api");
};

const DEL = "delete_account_accounts__account_id__delete";
const EXP =
  "export_personal_report_package_snapshot_reports_package_snapshots__snapshot_id__exports_get";
const UP = "upload_statement_statements_post";

describe("apiErrorStructured (AC12.27.3)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.unstubAllGlobals();
    resetRedirectGuard();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    resetRedirectGuard();
  });

  it.each([
    [
      409,
      { error_id: "conflict", detail: "Blocked", request_id: "req-123" },
      "conflict",
      "req-123",
      "Blocked",
    ],
    [
      409,
      {
        error_id: "conflict",
        detail: {
          message: "Classification suggestion was superseded by a newer run.",
          superseded_by_id: "sug-2",
          live_suggestion_id: "sug-2",
        },
        request_id: "req-409",
      },
      "conflict",
      "req-409",
      "Classification suggestion was superseded by a newer run.",
    ],
    [
      409,
      {
        error_id: "conflict",
        detail: { detail: "Nested detail message" },
        request_id: "req-409-nested",
      },
      "conflict",
      "req-409-nested",
      "Nested detail message",
    ],
    [
      503,
      {
        error_id: "service_unavailable",
        detail: "Advisor suggestions are temporarily unavailable.",
        request_id: "req-503",
      },
      "service_unavailable",
      "req-503",
      "Advisor suggestions are temporarily unavailable.",
    ],
    [
      422,
      JSON.stringify({
        detail: [
          { loc: ["query", "x"], msg: "field required", type: "missing" },
        ],
      }),
      null,
      null,
      "x: field required",
    ],
    [
      422,
      JSON.stringify({
        detail: [
          {
            loc: ["body", "email"],
            msg: "value is not a valid email address",
            type: "value_error",
          },
          { loc: ["body", "password"], msg: "field required", type: "missing" },
        ],
        error_id: "validation_error",
        request_id: "req-422",
      }),
      "validation_error",
      "req-422",
      "email: value is not a valid email address; password: field required",
    ],
    [500, "plain text failure", null, null, "plain text failure"],
  ] as const)(
    "test_AC12_27_3 status=%d",
    async (status, body, errorId, requestId, msg) => {
      stubStructuredFetch(status, body);
      let caught: unknown;
      try {
        await apiOperation("batch_update_matches_reconciliation_matches_post", {
          body: { action: "accept", match_ids: [] },
        });
      } catch (e) {
        caught = e;
      }
      expect(caught).toBeInstanceOf(ApiError);
      const err = caught as InstanceType<typeof ApiError>;
      expect([err.status, err.errorId, err.requestId]).toEqual([
        status,
        errorId,
        requestId,
      ]);
      expect(err.message).not.toContain("[object Object]");
      expect(err.message).toBe(msg ?? body);
    },
  );
}); // AC-meta.fe-http-client.22 AC12.27.3 test_AC12_27_3_api_error_carries_error_id

describe("apiOperationAllPages (#3156)", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    resetRedirectGuard();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reads every page of a list with a total", async () => {
    const rows = MAX_PAGE_LIMIT * 2 + 7;
    const fetchMock = pagedFetch(rows, true);
    vi.stubGlobal("fetch", fetchMock);
    const result = await apiOperationAllPages("list_statements_statements_get");
    expect(result.items).toHaveLength(rows);
    expect(result.total).toBe(rows);
    expect(
      result.items.map((item) => (item as unknown as { n: number }).n),
    ).toEqual(Array.from({ length: rows }, (_, i) => i));
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("stops at the total when the last page is full, and keeps the caller's query", async () => {
    const fetchMock = pagedFetch(MAX_PAGE_LIMIT * 2, true);
    vi.stubGlobal("fetch", fetchMock);
    const result = await apiOperationAllPages(
      "list_statement_runs_statements__statement_id__runs_get",
      { path: { statement_id: "s1" } },
    );
    expect(result.items).toHaveLength(MAX_PAGE_LIMIT * 2);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const urls = fetchMock.mock.calls.map(
      ([input]) => new URL(String(input), "http://localhost"),
    );
    expect(urls.map((url) => url.pathname)).toEqual([
      "/api/statements/s1/runs",
      "/api/statements/s1/runs",
    ]);
    expect(urls.map((url) => url.searchParams.get("offset"))).toEqual([
      "0",
      String(MAX_PAGE_LIMIT),
    ]);
  });

  it("raises after MAX_PAGES full pages when the server ignores offset", async () => {
    const fullPage = {
      items: Array.from({ length: MAX_PAGE_LIMIT }, (_, i) => ({ n: i })),
    };
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => fullPage,
      text: async () => JSON.stringify(fullPage),
      headers: { get: () => null },
    }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      apiOperationAllPages("list_statements_statements_get"),
    ).rejects.toThrow(/more than 200 full pages/);
    expect(fetchMock).toHaveBeenCalledTimes(MAX_PAGES);
  });

  it("stops at the first short page of a list without a total", async () => {
    const fetchMock = pagedFetch(MAX_PAGE_LIMIT + 1, false);
    vi.stubGlobal("fetch", fetchMock);
    const result = await apiOperationAllPages("list_statements_statements_get");
    expect(result.items).toHaveLength(MAX_PAGE_LIMIT + 1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("MAX_PAGE_LIMIT equals the limit maximum in openapi.json of each list that the screens read in full", () => {
    const paths = [
      "/statements",
      "/statements/pending-review",
      "/statements/{statement_id}/runs",
      "/reconciliation/transfers/pending",
    ];
    const maxima = paths.map(
      (path) =>
        openapi.paths[path].get.parameters?.find(
          (p) => p.in === "query" && p.name === "limit",
        )?.schema?.maximum,
    );
    expect(maxima).toEqual(paths.map(() => MAX_PAGE_LIMIT));
  });
});

describe("api client", () => {
  const fetchMock = vi.fn();
  const mockLoc = { href: "", pathname: "/dashboard" };
  const origLocationDesc = Object.getOwnPropertyDescriptor(window, "location");

  beforeEach(() => {
    resetRedirectGuard();
    fetchMock.mockReset();
    mockLoc.href = "";
    mockLoc.pathname = "/dashboard";
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(window, "location", {
      value: mockLoc,
      writable: true,
      configurable: true,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetRedirectGuard();
  });

  afterAll(() => {
    if (origLocationDesc) {
      Object.defineProperty(window, "location", origLocationDesc);
    }
  });

  it("serializes path/query & rejects missing path params", async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    });
    await apiOperation(X.OPS.DIV, {
      path: { ticker: "MSFT" },
      query: { limit: 5, offset: undefined, filter: null, tag: ["a", "b"] } as never,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      `${API_URL}/api/portfolio/MSFT/dividends?limit=5&tag=a&tag=b`,
      expect.objectContaining({ method: "GET", credentials: "include" }),
    );
    await expect(
      apiOperation(X.OPS.DIV, { path: { ticker: undefined as never } }),
    ).rejects.toThrow("Missing OpenAPI path parameter: ticker");
  });

  it.each(X.API_STATUS_CASES)("status %i", async (status, text, msg, href) => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status,
      text: async () => text,
    });
    await expect(apiOperation(X.OPS.BASE_CURR)).rejects.toThrow(msg);
    expect(mockLoc.href).toBe(href);
  });

  it("422 ApiError, SSR guard, redirect throw", () =>
    X.runApi422AndGuards(fetchMock, apiOperation, ApiError, mockLoc));

  it("stream, upload, download", () =>
    X.runApiClientStreamsCheck(
      fetchMock,
      apiOperationStream,
      apiOperationUpload,
      apiOperationDownload,
    ));
});

describe("apiFunctions", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    resetRedirectGuard();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    resetRedirectGuard();
  });

  it("cookies without Auth & 204/JSON", async () => {
    localStorage.setItem("finance_access_token", "stale-jwt");
    const f = X.makeFetchMock(200, { id: "u1", email: "a@example.com" });
    vi.stubGlobal("fetch", f);
    expect(await apiOperation(X.OPS.ME)).toEqual({
      id: "u1",
      email: "a@example.com",
    });
    expect(f).toHaveBeenCalledWith(
      expect.stringContaining("/api/auth/me"),
      expect.objectContaining({ credentials: "include" }),
    );
    expect(
      (f.mock.calls[0][1].headers as Record<string, string>).Authorization,
    ).toBeUndefined();
    vi.stubGlobal("fetch", X.makeFetchMock(204, null));
    expect(
      await apiOperation(X.OPS.ACC_DEL, { path: { account_id: "test" } }),
    ).toBeUndefined();
  });

  it.each(X.API_FN_CASES)("op %s", async (op, req, method, urlRe, body) => {
    const f = X.makeFetchMock(200, body);
    vi.stubGlobal("fetch", f);
    expect(await apiOperation(op as never, req as never)).toEqual(body);
    expect(String(f.mock.calls[0][0])).toMatch(urlRe);
    expect(f.mock.calls[0][1]?.method ?? "GET").toBe(method);
  });

  it("stream, upload, download", () =>
    X.runApiFnWrappersCheck(
      apiOperationStream,
      apiOperationUpload,
      apiOperationDownload,
    ));
});

describe("apiOperation runtime", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetModules();
    localStorage.clear();
    resetRedirectGuard();
  });

  it("AC-meta.public-boundary.3 runtime", async () => {
    const fm1 = vi
      .fn()
      .mockResolvedValueOnce(res([], "application/json"))
      .mockResolvedValueOnce(
        res("s", undefined, {
          "Content-Disposition": 'attachment; filename="s.csv"',
        }),
      )
      .mockResolvedValueOnce(
        res({ id: "s1", status: "pending" }, "application/json", undefined, 202),
      );
    vi.stubGlobal("fetch", fm1);
    const t = await load("test");
    const sig = new AbortController().signal;
    const fd = new FormData();
    fd.append("file", new Blob(["x"]), "s.csv");
    await t.apiOperation("get_journal_entry_journal_entries__entry_id__get", {
      path: { entry_id: "a/b" },
    } as never);
    expect(fm1).toHaveBeenCalledWith(
      expect.stringContaining("/api/journal-entries/a%2Fb"),
      expect.objectContaining({ credentials: "include" }),
    );
    await expect(t.apiOperation(DEL, {} as never)).rejects.toThrow(
      "Missing OpenAPI path parameter: account_id",
    );
    const dl1 = await t.apiOperationDownload(EXP, {
      path: { snapshot_id: "s/1" },
      query: { format: "csv" },
      headers: { "X-P": "1" },
      signal: sig,
    });
    await t.apiOperationUpload(UP, {
      body: fd,
      headers: { "X-P": "1" },
      signal: sig,
    });
    expect([dl1.filename, fm1.mock.calls[1]?.[0]]).toEqual([
      "s.csv",
      expect.stringContaining(
        "/api/reports/package/snapshots/s%2F1/exports?format=csv",
      ),
    ]);
    expect(fm1.mock.calls[2]?.[1]).toEqual(
      expect.objectContaining({ body: fd, method: "POST", signal: sig }),
    );

    const fm2 = vi.fn(async (u: string) =>
      u.includes("/api/chat")
        ? res("", undefined, { "X-Session-ID": "s-1" })
        : u.includes("/export")
          ? res("s", undefined, {
              "Content-Disposition": 'attachment; filename="s.json"',
            })
          : u.includes("/api/statements")
            ? res(
                { id: "s1", status: "pending" },
                "application/json",
                undefined,
                202,
              )
            : res({ status: "ok", denominator: 1 }, "application/json"),
    );
    vi.stubGlobal("fetch", fm2);
    const p = await load("production");
    await p.apiOperation("health_health_get");
    await expect(p.apiOperation(DEL, {} as never)).rejects.toThrow(
      "Missing OpenAPI path parameter: account_id",
    );
    const st = await p.apiOperationStream("chat_message_chat_post", {
      body: { message: "hi" },
    } as never);
    const dl2 = await p.apiOperationDownload(EXP, {
      path: { snapshot_id: "s1" },
      query: { format: "json" },
    });
    await p.apiOperationUpload(UP, { body: fd } as never);
    await p.apiOperation(
      "get_correction_loop_replay_statements_correction_loop_replay_get",
    );
    expect([st.sessionId, dl2.filename, fm2.mock.calls.length]).toEqual([
      "s-1",
      "s.json",
      5,
    ]);
  });
}); // AC-identity.fe-auth2.1 AC-meta.fe-http-client.1-21 AC-meta.fe-ia-nav.19
