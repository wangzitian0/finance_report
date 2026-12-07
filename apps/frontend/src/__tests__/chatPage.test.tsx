import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatPage from "@/app/(main)/chat/page";
import { CONSENT_KEY } from "@/lib/advisor/chatStorage";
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

  it("AC16.16.3 renders ChatPageClient over fetch wire boundary", async () => {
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
});
// AC-advisor.fe-chat.1
