import { fireEvent, render as R, screen as S, waitFor as W } from "@testing-library/react";
import { beforeEach, describe, expect as E, it, vi } from "vitest";
import ChatPanel from "@/components/chat/ChatPanel";
import { apiOperation, apiOperationStream } from "@/lib/api";
import * as X from "./helpers/shellTestFixtures";

vi.mock("@/lib/api", () => ({ apiOperation: vi.fn(), apiOperationStream: vi.fn() }));
vi.mock("next/link", async () => (await import("./helpers/shellTestFixtures")).linkMock);
const api = vi.mocked(apiOperation), stream = vi.mocked(apiOperationStream);
const mockChat = (s: unknown = X.CHAT_SUGGESTIONS, h: unknown = X.CHAT_EMPTY_HISTORY) => X.mockApiMap(api, { [X.OPS.SUG]: s, [X.OPS.CHAT_HIST]: h }, {});

describe("ChatPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks(); localStorage.clear(); localStorage.setItem("ai_chat_session_id", "sess-1");
    mockChat();
    stream.mockResolvedValue({ response: X.makeStreamRes("Assistant answer"), sessionId: "sess-2" });
  });

  it("AdvisorBrief, suggestion, New", async () => {
    R(<ChatPanel />); await X.checkChatBrief();
    X.clkTxt("How is cash flow?"); await S.findByText("Assistant answer");
    X.clkBtn("New"); await X.waitOp(api, X.OPS.CHAT_DEL, { path: { session_id: "sess-2" } });
    E(localStorage.getItem("ai_chat_session_id")).toBeNull();
  });

  it("citations, chips, bubbles, tables", async () => {
    stream.mockResolvedValue({ response: X.makeStreamRes("Your net worth is SGD 900.00", X.CHAT_GROUNDED_HEADERS), sessionId: "sess-2" });
    const v1 = R(<ChatPanel />); await W(() => X.noTxt(/Loading chat history/i));
    X.clkTxt("How is cash flow?"); await S.findByText("Your net worth is SGD 900.00");
    X.chkLnk("Balance Sheet TRUSTED", "/reports?tab=balance-sheet"); X.chkLnk("Review 2", "/reconciliation?tab=review-queue"); v1.unmount();

    mockChat({ suggestions: [] }, X.CHAT_TABLE_HISTORY);
    const { container } = R(<ChatPanel initialPrompt="Analyze this account" autoSendInitialPrompt={false} />);
    E(await S.findByTestId("chat-bubble-user")).toHaveClass("justify-end");
    E(S.getByTestId("chat-bubble-assistant")).toHaveClass("justify-start");
    X.checkChatTable(container);
  });

  it("sessions, send, auto-send without model selector", async () => {
    const v1 = R(<ChatPanel />); await X.runChatSessionsFlow(api, stream);
    E(S.queryByLabelText(/ai model/i)).toBeNull(); v1.unmount();
    R(<ChatPanel initialPrompt="Analyze my data" />);
    await W(() => E(stream).toHaveBeenCalledWith(X.OPS.CHAT_POST, E.objectContaining({ body: { message: "Analyze my data", session_id: "sess-1" } })));
  });

  it("prefills textarea without auto-sending when autoSendInitialPrompt is false", async () => {
    localStorage.clear();
    mockChat(X.CHAT_SUGGESTIONS, { sessions: [] });
    R(<ChatPanel initialPrompt="Explain this transaction" autoSendInitialPrompt={false} />);
    await W(() => X.noTxt(/Loading chat history/i));
    E(S.getByRole("textbox")).toHaveValue("Explain this transaction");
    E(stream).not.toHaveBeenCalled();
  });

  it("surfaces visible error alerts when suggestions or history fail", async () => {
    await X.runChatErrorStates(() => R(<ChatPanel />), stream);
    localStorage.clear();
    mockChat(
      () => Promise.reject(new Error("Suggestions 503")),
      () => Promise.reject(new Error("History 503")),
    );
    R(<ChatPanel />);
    await W(() => X.noTxt(/Loading chat history/i));
    const alerts = await S.findAllByRole("alert");
    E(alerts.map((el) => el.textContent).join(" ")).toMatch(/unavailable/i);
    E(alerts.map((el) => el.textContent).join(" ")).toMatch(/history/i);
    E(S.getAllByText("Unable to load chat history.")).toHaveLength(1);
    X.clkBtn("Sessions");
    E(S.queryByText("No saved conversations yet.")).toBeNull();
    E(S.getAllByText("Unable to load chat history.")).toHaveLength(1);
    E(S.getAllByRole("alert")).toHaveLength(2);
  });

  it.each([
    ["the request never arrives", () => stream.mockRejectedValueOnce(new TypeError("Failed to fetch"))],
    ["the connection drops mid-answer", () => stream.mockResolvedValueOnce({ response: brokenStream(), sessionId: "sess-2" })],
    ["the server ends the stream with an error", () => stream.mockResolvedValueOnce({ response: sse('event: error\ndata: {"error":"AI service temporarily unavailable."}\n\n'), sessionId: "sess-2" })],
  ])("keeps the question in the composer when %s, so one click sends it again", async (_case, fail) => {
    mockChat(X.CHAT_SUGGESTIONS, { sessions: [] });
    fail();
    R(<ChatPanel initialPrompt="Explain this transaction: 'GIRO' 12.00 SGD" autoSendInitialPrompt={false} />);
    await W(() => X.noTxt(/Loading chat history/i));
    X.clkBtn("Send");
    await W(() => E(stream).toHaveBeenCalledTimes(1));
    await W(() => E(S.getByRole("textbox")).toHaveValue("Explain this transaction: 'GIRO' 12.00 SGD"));
    E(S.getByRole("button", { name: "Send" })).toBeEnabled();

    X.clkBtn("Send");
    await S.findByText("Assistant answer");
    E(stream.mock.calls[1][1]).toMatchObject({ body: { message: "Explain this transaction: 'GIRO' 12.00 SGD" } });
    E(S.getByRole("textbox")).toHaveValue("");
  });

  it("does not overwrite what the user typed while the failing answer was on its way", async () => {
    mockChat(X.CHAT_SUGGESTIONS, { sessions: [] });
    let drop: (reason: Error) => void = () => {};
    stream.mockReturnValueOnce(new Promise((_, reject) => { drop = reject; }));
    R(<ChatPanel initialPrompt="First question" autoSendInitialPrompt={false} />);
    await W(() => E(S.getByRole("textbox")).toHaveValue("First question"));
    X.clkBtn("Send");
    fireEvent.change(S.getByRole("textbox"), { target: { value: "Second question" } });
    drop(new TypeError("Failed to fetch"));
    await S.findAllByText("Failed to fetch");
    E(S.getByRole("textbox")).toHaveValue("Second question");
  });
});

const sse = (frames: string) => new Response(frames, { headers: { "Content-Type": "text/event-stream" } });
const brokenStream = () => {
  let sent = false;
  return new Response(new ReadableStream({
    pull(controller) {
      if (sent) return controller.error(new TypeError("network error"));
      sent = true;
      controller.enqueue(new TextEncoder().encode('event: delta\ndata: {"text":"Half of an"}\n\n'));
    },
  }));
};
