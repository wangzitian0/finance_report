import { afterEach, beforeEach, expect, it, vi } from "vitest";
const stubFetch = (status: number, body: unknown) =>
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue({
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
beforeEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});
afterEach(() => vi.unstubAllGlobals());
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
      detail: [{ loc: ["query", "x"], msg: "field required", type: "missing" }],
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
    stubFetch(status, body);
    const { apiOperation, ApiError } = await import("../lib/api");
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
// AC-meta.fe-http-client.22 AC12.27.3 test_AC12_27_3_api_error_carries_error_id
