import { API_OPERATIONS, type ApiOperationId } from "./api-operations";
import type { components, operations } from "./api-types";

/**
 * API base URL for backend requests.
 *
 * - Local development: Empty string can be proxied by Next.js rewrites
 * - Production: Can be empty (same-origin) or set to backend domain
 *
 * When empty, API calls use relative paths (e.g., /api/accounts).
 */
export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "")
  .trim()
  .replace(/\/$/, "");

// Redirect guard to prevent concurrent 401s from racing
let redirecting = false;

function handle401Redirect(): never {
  if (typeof window === "undefined") {
    // SSR context - log for debugging
    console.error("[api] 401 Unauthorized in SSR context - cannot redirect");
    throw new Error("Authentication required");
  }

  if (!redirecting && window.location.pathname !== "/login") {
    redirecting = true;
    try {
      window.location.href = "/login";
    } catch (err) {
      console.error("[api] Failed to redirect to login:", err);
      throw new Error("Authentication required - redirect failed");
    }
  }
  throw new Error("Authentication required");
}

export function resetRedirectGuard(): void {
  redirecting = false;
}

/**
 * Structured API error (#1005).
 *
 * The backend returns `{ error_id, detail, request_id }` for every failure.
 * `ApiError` carries the machine-readable `errorId` so callers can branch on a
 * stable code (e.g. `err.errorId === "conflict"`) instead of matching `message`
 * text. It extends `Error`, so existing `err instanceof Error` / `err.message`
 * call sites keep working unchanged.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly errorId: string | null;
  readonly requestId: string | null;
  readonly body: ApiErrorEnvelope | null;

  constructor(
    message: string,
    status: number,
    errorId: string | null = null,
    requestId: string | null = null,
    body: ApiErrorEnvelope | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.errorId = errorId;
    this.requestId = requestId;
    this.body = body;
  }
}

export type ApiErrorEnvelope =
  | components["schemas"]["ErrorResponse"]
  | components["schemas"]["HTTPValidationError"];

function formatValidationDetail(detail: unknown[]): string | null {
  const parts = detail
    .map((item) => {
      if (typeof item === "string") return item.trim();
      if (!item || typeof item !== "object") return "";
      const record = item as { loc?: unknown; msg?: unknown };
      const msg = typeof record.msg === "string" ? record.msg.trim() : "";
      if (!msg) return "";
      const rawLoc = Array.isArray(record.loc) ? record.loc.map(String) : [];
      const locParts =
        rawLoc.length > 1 &&
        ["body", "query", "path", "header", "cookie"].includes(rawLoc[0])
          ? rawLoc.slice(1)
          : rawLoc;
      const field = locParts.filter(Boolean).join(".");
      return field ? `${field}: ${msg}` : msg;
    })
    .filter(Boolean);
  return parts.length > 0 ? parts.join("; ") : null;
}

/** Parse a backend error body into `{ message, errorId, requestId }`. */
function parseApiError(
  errorText: string,
  status: number,
): {
  message: string;
  errorId: string | null;
  requestId: string | null;
  body: ApiErrorEnvelope | null;
} {
  let message = `Request failed with ${status}`;
  let errorId: string | null = null;
  let requestId: string | null = null;
  let body: ApiErrorEnvelope | null = null;
  if (errorText) {
    try {
      const parsed = JSON.parse(errorText);
      if (parsed && typeof parsed === "object") {
        body = parsed as ApiErrorEnvelope;
        const parsedBody = parsed as {
          detail?: unknown;
          error_id?: string;
          request_id?: string;
        };
        if (typeof parsedBody.detail === "string") {
          message = parsedBody.detail;
        } else if (Array.isArray(parsedBody.detail)) {
          message =
            formatValidationDetail(parsedBody.detail) ??
            `Request failed with ${status}`;
        } else if (parsedBody.detail && typeof parsedBody.detail === "object") {
          const detailRecord = parsedBody.detail as {
            message?: unknown;
            detail?: unknown;
          };
          if (
            typeof detailRecord.message === "string" &&
            detailRecord.message.trim()
          ) {
            message = detailRecord.message;
          } else if (
            typeof detailRecord.detail === "string" &&
            detailRecord.detail.trim()
          ) {
            message = detailRecord.detail;
          } else {
            message = errorText;
          }
        } else {
          message = errorText;
        }
        errorId = parsedBody.error_id ?? null;
        requestId = parsedBody.request_id ?? null;
      } else {
        message = errorText;
      }
    } catch {
      message = errorText;
    }
  }
  return { message, errorId, requestId, body };
}

type ParametersOf<Id extends ApiOperationId> = operations[Id]["parameters"];
type RequiredParameter<
  Id extends ApiOperationId,
  Name extends "path" | "query",
> =
  ParametersOf<Id> extends Record<Name, infer Value>
    ? [Value] extends [never]
      ? {}
      : { [Key in Name]: Value }
    : ParametersOf<Id> extends Partial<Record<Name, infer Value>>
      ? [Value] extends [never]
        ? {}
        : { [Key in Name]?: Value }
      : {};
type RequestBodyOf<Id extends ApiOperationId> = operations[Id] extends {
  requestBody: { content: { "application/json": infer Body } };
}
  ? { body: Body }
  : operations[Id] extends {
        requestBody?: { content: { "application/json": infer Body } };
      }
    ? { body?: Body }
    : {};
type JsonContent<Value> = Value extends {
  content: { "application/json": infer Body };
}
  ? Body
  : undefined;
type SuccessStatus = 200 | 201 | 202 | 204;
export type ApiOperationResponse<Id extends ApiOperationId> = JsonContent<
  operations[Id]["responses"][Extract<
    keyof operations[Id]["responses"],
    SuccessStatus
  >]
>;
export type ApiOperationRequest<Id extends ApiOperationId> = RequiredParameter<
  Id,
  "path"
> &
  RequiredParameter<Id, "query"> &
  RequestBodyOf<Id> & {
    headers?: HeadersInit;
    signal?: AbortSignal;
  };
type RequiredKeys<Value> = {
  [Key in keyof Value]-?: object extends Pick<Value, Key> ? never : Key;
}[keyof Value];
export type ApiOperationArgs<Id extends ApiOperationId> =
  RequiredKeys<ApiOperationRequest<Id>> extends never
    ? [request?: ApiOperationRequest<Id>]
    : [request: ApiOperationRequest<Id>];
export type MultipartOperationId = {
  [Id in ApiOperationId]: operations[Id] extends {
    requestBody: { content: { "multipart/form-data": unknown } };
  }
    ? Id
    : never;
}[ApiOperationId];
export type ApiOperationUploadRequest<Id extends MultipartOperationId> =
  RequiredParameter<Id, "path"> &
    RequiredParameter<Id, "query"> & {
      body: FormData;
      headers?: HeadersInit;
      signal?: AbortSignal;
    };

function materializeOperationPath(
  template: string,
  pathParameters: Record<string, unknown> | undefined,
): string {
  return template.replace(/\{([^}]+)\}/g, (_placeholder, name: string) => {
    const value = pathParameters?.[name];
    if (value === undefined || value === null) {
      throw new Error(`Missing OpenAPI path parameter: ${name}`);
    }
    return encodeURIComponent(String(value));
  });
}

function appendOperationQuery(path: string, query: object | undefined): string {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [name, rawValue] of Object.entries(query)) {
    if (rawValue === undefined || rawValue === null) continue;
    const values = Array.isArray(rawValue) ? rawValue : [rawValue];
    for (const value of values) params.append(name, String(value));
  }
  const encoded = params.toString();
  return encoded ? `${path}?${encoded}` : path;
}

interface OperationParts {
  path?: Record<string, unknown>;
  query?: object;
  body?: unknown;
  headers?: HeadersInit;
  signal?: AbortSignal;
}

/** Absolute URL of an operation: the generated path with its parameters and query. */
function operationUrl(operationId: ApiOperationId, parts: OperationParts): string {
  const path = appendOperationQuery(
    materializeOperationPath(API_OPERATIONS[operationId].path, parts.path),
    parts.query,
  );
  return `${API_URL}${path}`;
}

/**
 * The one request function. It sends the operation, redirects on 401 and
 * throws an {@link ApiError} on any other non-2xx status.
 */
async function send(
  operationId: ApiOperationId,
  request: unknown,
  { body, json }: { body?: BodyInit; json: boolean },
): Promise<Response> {
  const parts = (request ?? {}) as OperationParts;
  const res = await fetch(operationUrl(operationId, parts), {
    method: API_OPERATIONS[operationId].method,
    body,
    credentials: "include",
    headers: {
      // A FormData body sets its own Content-Type, with the boundary.
      ...(json ? { "Content-Type": "application/json" } : {}),
      ...(parts.headers || {}),
    },
    signal: parts.signal,
  });

  if (!res.ok) {
    if (res.status === 401) {
      handle401Redirect();
    }

    const errorText = await res.text();
    const { message, errorId, requestId, body: errorBody } = parseApiError(
      errorText,
      res.status,
    );
    throw new ApiError(message, res.status, errorId, requestId, errorBody);
  }
  return res;
}

function jsonBody(parts: OperationParts): string | undefined {
  return parts.body === undefined ? undefined : JSON.stringify(parts.body);
}

export async function apiOperation<Id extends ApiOperationId>(
  operationId: Id,
  ...args: ApiOperationArgs<Id>
): Promise<ApiOperationResponse<Id>> {
  const request = (args[0] ?? {}) as ApiOperationRequest<Id>;
  const res = await send(operationId, request, {
    body: jsonBody(request as OperationParts),
    json: true,
  });
  // 204 No Content has no response body
  if (res.status === 204) {
    return undefined as ApiOperationResponse<Id>;
  }
  return (await res.json()) as ApiOperationResponse<Id>;
}

export interface StreamResponse {
  response: Response;
  sessionId: string | null;
}

export async function apiOperationStream<Id extends ApiOperationId>(
  operationId: Id,
  request: ApiOperationRequest<Id>,
): Promise<StreamResponse> {
  const response = await send(operationId, request, {
    body: jsonBody(request as OperationParts),
    json: true,
  });
  return { response, sessionId: response.headers.get("X-Session-Id") };
}

export interface DownloadResponse {
  blob: Blob;
  filename: string | null;
}

function getFilenameFromContentDisposition(
  value: string | null,
): string | null {
  if (!value) return null;

  const utf8Match = value.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim());
    } catch {
      return utf8Match[1].trim();
    }
  }

  const match = value.match(/filename=(?:"([^"]+)"|([^;]+))/i);
  return match?.[1]?.trim() ?? match?.[2]?.trim() ?? null;
}

export async function apiOperationDownload<Id extends ApiOperationId>(
  operationId: Id,
  request: ApiOperationRequest<Id>,
): Promise<DownloadResponse> {
  const res = await send(operationId, request, { json: false });
  return {
    blob: await res.blob(),
    filename: getFilenameFromContentDisposition(
      res.headers.get("Content-Disposition"),
    ),
  };
}

export async function apiOperationUpload<Id extends MultipartOperationId>(
  operationId: Id,
  request: ApiOperationUploadRequest<Id>,
): Promise<ApiOperationResponse<Id>> {
  const res = await send(operationId, request, {
    body: request.body,
    json: false,
  });
  // 204 No Content has no response body
  if (res.status === 204) {
    return undefined as ApiOperationResponse<Id>;
  }
  return (await res.json()) as ApiOperationResponse<Id>;
}
