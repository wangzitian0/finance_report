import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Analytics } from "@/components/RootClients";
import {
  ANALYTICS_EVENTS,
  sanitizeAnalyticsProps,
  track,
} from "@/lib/observability/analytics";
const openPanelProps = vi.hoisted(() => ({
  current: null as Record<string, unknown> | null,
}));
vi.mock("@openpanel/nextjs", () => ({
  OpenPanelComponent: vi.fn((props: Record<string, unknown>) => {
    openPanelProps.current = props;
    return <div data-testid="openpanel" />;
  }),
}));
describe("Analytics", () => {
  it("renders nothing (no-op) when clientId is unset — safety contract", () => {
    openPanelProps.current = null;
    const { container } = render(<Analytics />);
    expect(container).toBeEmptyDOMElement();
    expect(openPanelProps.current).toBeNull();
  });
  it("renders nothing when clientId or apiUrl is empty / whitespace (fail-closed)", () => {
    openPanelProps.current = null;
    const { container, rerender } = render(
      <Analytics clientId="" apiUrl="https://op.example.com/api" />,
    );
    expect(container).toBeEmptyDOMElement();
    rerender(<Analytics clientId="   " apiUrl="https://op.example.com/api" />);
    expect(container).toBeEmptyDOMElement();
    rerender(<Analytics clientId="real-client-id" />);
    expect(container).toBeEmptyDOMElement();
    rerender(<Analytics clientId="real-client-id" apiUrl="   " />);
    expect(container).toBeEmptyDOMElement();
    expect(openPanelProps.current).toBeNull();
  });
  it("renders OpenPanelComponent with deployment_environment, service, source and calls setGlobalProperties", () => {
    const op = vi.fn();
    (window as { op?: unknown }).op = op;
    try {
      render(
        <Analytics
          clientId="real-client-id"
          apiUrl="https://op.example.com/api"
          scriptUrl="https://op.example.com/op1.js"
          environment="staging"
        />,
      );
      const expectedProps = {
        deployment_environment: "staging",
        service: "finance-report-frontend",
        source: "frontend",
      };
      expect(openPanelProps.current).toMatchObject({
        clientId: "real-client-id",
        apiUrl: "https://op.example.com/api",
        scriptUrl: "https://op.example.com/op1.js",
        trackScreenViews: true,
        globalProperties: expectedProps,
      });
      expect(op).toHaveBeenCalledWith("setGlobalProperties", expectedProps);
    } finally {
      delete (window as { op?: unknown }).op;
    }
  });
  it("omits deployment_environment when env not provided while keeping service and source", () => {
    render(<Analytics clientId="real-client-id" apiUrl="https://op.example.com/api" />);
    expect(openPanelProps.current).toMatchObject({
      clientId: "real-client-id",
      apiUrl: "https://op.example.com/api",
      globalProperties: {
        service: "finance-report-frontend",
        source: "frontend",
      },
    });
  });
  it("error boundary swallows a render error from OpenPanelComponent (no rethrow)", async () => {
    const { OpenPanelComponent } = await import("@openpanel/nextjs");
    const mocked = vi.mocked(OpenPanelComponent);
    const original = mocked.getMockImplementation();
    mocked.mockImplementation(() => {
      throw new Error("boom");
    });
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const { container } = render(
      <Analytics clientId="real-client-id" apiUrl="https://op.example.com/api" />,
    );
    expect(container).toBeEmptyDOMElement();
    errorSpy.mockRestore();
    if (original) {
      mocked.mockImplementation(original);
    }
  });
});

describe("analytics track wrapper", () => {
  const op = vi.fn();
  beforeEach(() => {
    op.mockReset();
    op.mockImplementation(() => {});
    (window as { op?: unknown }).op = op;
  });
  afterEach(() => {
    delete (window as { op?: unknown }).op;
  });

  it("exposes a typed taxonomy of at least six named product events", () => {
    const names = Object.values(ANALYTICS_EVENTS);
    expect(new Set(names).size).toBe(names.length);
    expect(names.length).toBeGreaterThanOrEqual(6);
    expect(names).toEqual(
      expect.arrayContaining([
        "signup",
        "upload_started",
        "upload_succeeded",
        "upload_failed",
        "review_approved",
        "report_generated",
      ]),
    );
  });
  it("forwards a sanitized payload to the OpenPanel command queue", () => {
    track(ANALYTICS_EVENTS.UPLOAD_SUCCEEDED, {
      institution: "dbs",
      count: 3,
      ok: true,
    });
    expect(op).toHaveBeenCalledTimes(1);
    expect(op).toHaveBeenCalledWith("track", "upload_succeeded", {
      institution: "dbs",
      count: 3,
      ok: true,
    });
  });
  it("defaults to an empty property bag", () => {
    track(ANALYTICS_EVENTS.SIGNUP);
    expect(op).toHaveBeenCalledWith("track", "signup", {});
  });
  it("is a no-op when the SDK is not configured (no global queue)", () => {
    (window as { op?: unknown }).op = undefined;
    expect(() =>
      track(ANALYTICS_EVENTS.REPORT_GENERATED, { format: "pdf" }),
    ).not.toThrow();
    expect(op).not.toHaveBeenCalled();
  });
  it("is non-blocking: never throws when the SDK throws", () => {
    op.mockImplementation(() => {
      throw new Error("SDK boom");
    });
    expect(() =>
      track(ANALYTICS_EVENTS.REPORT_GENERATED, { format: "pdf" }),
    ).not.toThrow();
  });
  it("drops PII keys, PII-looking values, and undefined props", () => {
    track(ANALYTICS_EVENTS.UPLOAD_FAILED, {
      email: "user@example.com",
      amount: 1234.56,
      account_number: "12345678",
      contact: "person@example.com",
      iban: "DE89370400440532013000",
      ref: "987654321098",
      passwd: "p",
      api_key: "k",
      access_key: "ak",
      credential: "c",
      authorization: "Bearer t",
      cookie: "sid=1",
      database_url: "postgres://u:p@h/d",
      redis_url: "redis://h:6379",
      reason: "balance_mismatch",
      retry: false,
      skipped: undefined,
    });
    expect(op).toHaveBeenCalledWith("track", "upload_failed", {
      reason: "balance_mismatch",
      retry: false,
    });
  });
  it("sanitizeAnalyticsProps is pure and keeps short numeric ids", () => {
    expect(
      sanitizeAnalyticsProps({ statement_id: "abc-123", page: 2 }),
    ).toEqual({ statement_id: "abc-123", page: 2 });
  });
  it("keeps opaque UUID ids but still drops pure-digit account strings", () => {
    expect(
      sanitizeAnalyticsProps({
        statement_id: "550e8400-e29b-41d4-a716-446655440000",
      }),
    ).toEqual({ statement_id: "550e8400-e29b-41d4-a716-446655440000" });
    expect(sanitizeAnalyticsProps({ ref: "1234 5678 9012 3456" })).toEqual({});
  });
});
