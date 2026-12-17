import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatPage from "@/app/(main)/chat/page";
import { CONSENT_KEY, PENDING_CHAT_PROMPT_KEY } from "@/lib/advisor/chatStorage";
import { setTestUrl } from "./helpers/nextNavigation";
import * as X from "./helpers/shellTestFixtures";

vi.mock(
  "next/link",
  async () => (await import("./helpers/shellTestFixtures")).linkMock,
);
vi.mock(
  "next/navigation",
  async () => (await import("./helpers/nextNavigation")).nextNavigationMock,
);

function jsonResponse(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(body)),
    json: () => Promise.resolve(body),
    headers: { get: () => null },
  };
}

describe("ChatPage", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    setTestUrl("/chat");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders ChatPageClient over fetch wire boundary", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/chat/suggestions")) {
        return jsonResponse(200, X.CHAT_SUGGESTIONS);
      }
      if (url.includes("/api/chat/history")) {
        return jsonResponse(200, { sessions: [] });
      }
      return jsonResponse(404, { detail: "Unexpected route" });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<ChatPage />);

    expect(
      await screen.findByRole("heading", { name: "AI Advisor" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("How is cash flow?"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Report package is blocked by one review-required item."),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "I understand" }));
    await waitFor(() =>
      expect(localStorage.getItem(CONSENT_KEY)).toBe("accepted"),
    );
    expect(screen.queryByRole("region", { name: "Disclaimer" })).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/chat/suggestions"),
      expect.any(Object),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/chat/history"),
      expect.any(Object),
    );
  });

  it("prefills pending sessionStorage prompt without auto-sending and clears storage after mount", async () => {
    sessionStorage.setItem(PENDING_CHAT_PROMPT_KEY, "Review flagged row");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/chat/suggestions")) {
        return jsonResponse(200, X.CHAT_SUGGESTIONS);
      }
      if (url.includes("/api/chat/history")) {
        return jsonResponse(200, { sessions: [] });
      }
      return jsonResponse(404, { detail: "Unexpected route" });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<ChatPage />);

    await waitFor(() =>
      expect(sessionStorage.getItem(PENDING_CHAT_PROMPT_KEY)).toBeNull(),
    );
    await waitFor(() =>
      expect(screen.getByRole("textbox")).toHaveValue("Review flagged row"),
    );
    expect(
      fetchMock.mock.calls.some(([input]) => String(input).includes("/api/chat/message") || (String(input).endsWith("/api/chat"))),
    ).toBe(false);
  });

  it("renders degraded banner with retry button when suggestions degrade to fallback", async () => {
    let calls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/chat/suggestions")) {
        calls += 1;
        return jsonResponse(
          200,
          calls === 1
            ? {
                suggestions: ["What is my current net worth?"],
                structured_suggestions: [],
                degraded: true,
                degraded_reason: "TimeoutError",
              }
            : X.CHAT_SUGGESTIONS,
        );
      }
      if (url.includes("/api/chat/history")) {
        return jsonResponse(200, { sessions: [] });
      }
      return jsonResponse(404, { detail: "Unexpected route" });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<ChatPage />);

    const banner = await screen.findByTestId("chat-suggestions-degraded-banner");
    expect(banner).toHaveTextContent(/degraded/i);
    expect(banner).toHaveTextContent(/TimeoutError/);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByTestId("chat-suggestions-degraded-banner")).toBeNull(),
    );
    expect(
      screen.getByText("Report package is blocked by one review-required item."),
    ).toBeInTheDocument();
  });
});
