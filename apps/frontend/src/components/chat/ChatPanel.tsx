"use client";

import type { KeyboardEvent } from "react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowUp, Bot, Loader2, MessageSquareText, PanelLeft } from "lucide-react";

import { apiOperation, apiOperationStream } from "@/lib/api";
import type { Schemas } from "@/lib/api-schema";
import { normalizeAdvisorSuggestions } from "@/lib/types";
import type {
  AdvisorSuggestion,
  ChatActionChip,
  ChatCitation,
  ChatResponseMetadata,
  ChatSuggestionsResponse,
} from "@/lib/types";
import {
  AdvisorBrief,
  safeAdvisorHref,
} from "@/components/chat/AdvisorBrief";
import { Sheet } from "@/components/ui/Overlay";
import { MarkdownMessage } from "@/components/chat/MarkdownMessage";

const DISCLAIMER_EN = "The above analysis is for reference only.";
const DISCLAIMER_ZH = "\u4ee5\u4e0a\u5206\u6790\u4ec5\u4f9b\u53c2\u8003\u3002";
const SESSION_KEY = "ai_chat_session_id";

type ChatRole = "user" | "assistant";
interface ChatBubbleViewModel {
  id: string;
  role: ChatRole;
  content: string;
  streaming?: boolean;
  citations?: ChatCitation[];
  actions?: ChatActionChip[];
}
type ChatSessionResponse = Schemas["ChatSessionResponse"];
type ChatHistoryResponse = Schemas["ChatHistoryResponse"];
interface ChatPanelProps {
  initialPrompt?: string | null;
  autoSendInitialPrompt?: boolean;
}

const getBrowserLanguage = () =>
  typeof window === "undefined"
    ? "en"
    : navigator.language.toLowerCase().startsWith("zh")
      ? "zh"
      : "en";
const splitDisclaimer = (content: string) => {
  if (content.trim().endsWith(DISCLAIMER_EN))
    return {
      body: content.replace(DISCLAIMER_EN, "").trim(),
      disclaimer: DISCLAIMER_EN,
    };
  if (content.trim().endsWith(DISCLAIMER_ZH))
    return {
      body: content.replace(DISCLAIMER_ZH, "").trim(),
      disclaimer: DISCLAIMER_ZH,
    };
  return { body: content, disclaimer: "" };
};
const formatErrorMessage = (error: unknown) =>
  error instanceof Error ? error.message : "Unable to send the message.";
const parseChatMetadata = (
  response: Response,
): Pick<ChatBubbleViewModel, "citations" | "actions"> | undefined => {
  const headers = response.headers as Headers | undefined;
  const raw =
    typeof headers?.get === "function"
      ? headers.get("X-Advisor-Metadata")
      : null;
  if (!raw) return undefined;
  try {
    const parsed = JSON.parse(raw) as Partial<ChatResponseMetadata>;
    const citations = Array.isArray(parsed.citations)
      ? parsed.citations.filter(
          (citation): citation is ChatCitation =>
            typeof citation?.label === "string" &&
            typeof citation?.source_ref === "string" &&
            typeof citation?.confidence_tier === "string" &&
            typeof citation?.href === "string",
        )
      : [];
    const actions = Array.isArray(parsed.actions)
      ? parsed.actions.filter(
          (action): action is ChatActionChip =>
            typeof action?.kind === "string" &&
            typeof action?.label === "string" &&
            typeof action?.href === "string",
        )
      : [];
    return citations.length || actions.length
      ? { citations, actions }
      : undefined;
  } catch {
    return undefined;
  }
};

export default function ChatPanel({
  initialPrompt,
  autoSendInitialPrompt = true,
}: ChatPanelProps) {
  const [messages, setMessages] = useState<ChatBubbleViewModel[]>([]);
  const [input, setInput] = useState("");
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [isStreaming, setIsStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [suggestionsError, setSuggestionsError] = useState<string | null>(null);
  const [suggestionsDegraded, setSuggestionsDegraded] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [advisorSuggestions, setAdvisorSuggestions] = useState<
    AdvisorSuggestion[]
  >([]);
  const [chatSessions, setChatSessions] = useState<ChatSessionResponse[]>([]);
  const [sessionsOpen, setSessionsOpen] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [initialPromptHandled, setInitialPromptHandled] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const language = useMemo(() => getBrowserLanguage(), []);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(
        Math.max(textareaRef.current.scrollHeight, 40),
        160,
      )}px`;
    }
  }, [input]);

  const scrollToBottom = useCallback(() => {
    if (scrollRef.current)
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, []);

  const fetchSuggestions = useCallback(async () => {
    try {
      const data = await apiOperation("suggestions_chat_suggestions_get", {
        query: { language, include_structured: true },
      });
      setSuggestionsError(null);
      setSuggestionsDegraded(
        data.degraded
          ? data.degraded_reason
            ? `Live advisor context is temporarily degraded (${data.degraded_reason}). Showing fallback suggestions.`
            : "Live advisor context is temporarily degraded. Showing fallback suggestions."
          : null,
      );
      setSuggestions(data.suggestions || []);
      setAdvisorSuggestions(
        normalizeAdvisorSuggestions(data.structured_suggestions),
      );
    } catch {
      setSuggestions([]);
      setAdvisorSuggestions([]);
      setSuggestionsDegraded(null);
      setSuggestionsError("Advisor suggestions are temporarily unavailable.");
    }
  }, [language]);

  const refreshSessionList = useCallback(async () => {
    const data = await apiOperation("chat_history_chat_history_get", {
      query: { limit: 50 },
    });
    setHistoryError(null);
    setChatSessions(data.sessions || []);
    return data.sessions || [];
  }, []);

  const loadSession = useCallback(async (nextSessionId: string) => {
    setLoadingHistory(true);
    setHistoryError(null);
    try {
      const data = await apiOperation("chat_history_chat_history_get", {
        query: { session_id: nextSessionId },
      });
      const session = data.sessions[0];
      if (session) {
        setSessionId(session.id);
        // Persisted history may include a "system" role (prompt/context
        // messages); only user/assistant turns render as chat bubbles.
        setMessages(
          (session.messages ?? [])
            .filter(
              (m): m is typeof m & { role: ChatRole } =>
                m.role === "user" || m.role === "assistant",
            )
            .map((m) => ({ id: m.id, role: m.role, content: m.content })),
        );
        localStorage.setItem(SESSION_KEY, session.id);
      }
    } catch {
      localStorage.removeItem(SESSION_KEY);
      setSessionId(null);
      setMessages([]);
      setHistoryError("Unable to load chat history.");
    } finally {
      setLoadingHistory(false);
    }
  }, []);

  const loadHistory = useCallback(async () => {
    const storedSession =
      typeof window !== "undefined" ? localStorage.getItem(SESSION_KEY) : null;
    setHistoryError(null);
    try {
      const sessions = await refreshSessionList();
      const selectedSession =
        storedSession &&
        sessions.some((session) => session.id === storedSession)
          ? storedSession
          : sessions[0]?.id;
      if (selectedSession) {
        await loadSession(selectedSession);
      } else {
        setLoadingHistory(false);
      }
    } catch {
      if (storedSession) {
        await loadSession(storedSession);
      } else {
        setHistoryError("Unable to load chat history.");
        setLoadingHistory(false);
      }
    }
  }, [loadSession, refreshSessionList]);

  useEffect(() => {
    fetchSuggestions();
    loadHistory();
  }, [fetchSuggestions, loadHistory]);
  useEffect(() => {
    scrollToBottom();
  }, [messages, scrollToBottom]);

  const updateMessage = useCallback(
    (
      id: string,
      content: string,
      streaming?: boolean,
      metadata?: Pick<ChatBubbleViewModel, "citations" | "actions">,
    ) => {
      setMessages((prev) =>
        prev.map((i) =>
          i.id === id ? { ...i, content, streaming, ...(metadata ?? {}) } : i,
        ),
      );
    },
    [],
  );

  const handleStream = useCallback(
    async (
      response: Response,
      assistantId: string,
      metadata?: Pick<ChatBubbleViewModel, "citations" | "actions">,
    ): Promise<boolean> => {
      const reader = response.body?.getReader();
      if (!reader) {
        updateMessage(
          assistantId,
          "No response stream available.",
          false,
          metadata,
        );
        return false;
      }
      const decoder = new TextDecoder();
      let buffer = "";
      let aggregated = "";
      let streamError: string | null = null;
      const consumeFrames = (flush: boolean) => {
        const normalized = buffer.replace(/\r\n/g, "\n");
        const parts = normalized.split("\n\n");
        buffer = flush ? "" : (parts.pop() ?? "");
        const frames = flush ? parts.concat(normalized.endsWith("\n\n") ? [] : []) : parts;
        for (const frame of frames) {
          if (!frame.trim()) continue;
          let eventType = "message";
          const dataLines: string[] = [];
          for (const line of frame.split("\n")) {
            if (line.startsWith("event:")) {
              eventType = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trimStart());
            }
          }
          if (dataLines.length === 0) continue;
          const rawData = dataLines.join("\n");
          if (eventType === "delta") {
            const parsed = JSON.parse(rawData) as { text?: string };
            if (parsed.text) {
              aggregated += parsed.text;
              updateMessage(assistantId, aggregated, true, metadata);
            }
          } else if (eventType === "error") {
            const parsed = JSON.parse(rawData) as { error?: string };
            streamError = parsed.error || "AI stream interrupted — please retry.";
          }
        }
      };
      while (true) {
        const { value, done } = await reader.read();
        if (done) {
          break;
        }
        if (value) {
          buffer += decoder.decode(value, { stream: true });
          consumeFrames(false);
        }
      }
      buffer += decoder.decode();
      consumeFrames(true);
      if (streamError) {
        setError(streamError);
      }
      updateMessage(assistantId, aggregated, false, metadata);
      return streamError === null;
    },
    [updateMessage],
  );

  /** Puts an unanswered question back in the composer, unless the user has typed something else. */
  const keepForRetry = useCallback((question: string) => {
    setInput((current) => current || question);
  }, []);

  const sendMessage = useCallback(
    async (text?: string) => {
      const messageText = (text ?? input).trim();
      if (!messageText || isStreaming) return;
      const userMessage: ChatBubbleViewModel = {
        id: `user-${Date.now()}`,
        role: "user",
        content: messageText,
      };
      const assistantId = `assistant-${Date.now()}`;
      const assistantMessage: ChatBubbleViewModel = {
        id: assistantId,
        role: "assistant",
        content: "",
        streaming: true,
      };
      setMessages((prev) => [...prev, userMessage, assistantMessage]);
      setInput("");
      setIsStreaming(true);
      setError(null);
      try {
        const { response: res, sessionId: newSessionId } =
          await apiOperationStream("chat_message_chat_post", {
            body: {
              message: messageText,
              session_id: sessionId,
            },
          });
        if (newSessionId) {
          setSessionId(newSessionId);
          localStorage.setItem(SESSION_KEY, newSessionId);
        }
        const metadata = parseChatMetadata(res);
        if (metadata) updateMessage(assistantId, "", true, metadata);
        const answered = await handleStream(res, assistantId, metadata);
        if (!answered) keepForRetry(messageText);
        void refreshSessionList();
        setIsStreaming(false);
      } catch (err) {
        setError(formatErrorMessage(err));
        updateMessage(assistantId, formatErrorMessage(err), false);
        keepForRetry(messageText);
        setIsStreaming(false);
      }
    },
    [
      handleStream,
      input,
      isStreaming,
      keepForRetry,
      refreshSessionList,
      sessionId,
      updateMessage,
    ],
  );

  useEffect(() => {
    if (initialPromptHandled || !initialPrompt || loadingHistory) return;
    if (messages.length > 0 || historyError !== null || !autoSendInitialPrompt) {
      setInput(initialPrompt);
      setInitialPromptHandled(true);
      return;
    }
    setInitialPromptHandled(true);
    void sendMessage(initialPrompt);
  }, [
    autoSendInitialPrompt,
    historyError,
    initialPrompt,
    initialPromptHandled,
    loadingHistory,
    messages.length,
    sendMessage,
  ]);

  const clearSession = async () => {
    if (sessionId) {
      try {
        await apiOperation("delete_session_chat_sessions__session_id__delete", {
          path: { session_id: sessionId },
        });
      } catch {
        // Session deletion is best-effort; ignore network errors
      }
    }
    localStorage.removeItem(SESSION_KEY);
    setSessionId(null);
    setMessages([]);
    void refreshSessionList();
  };

  const sessionTitle = (session: ChatSessionResponse) =>
    session.title || session.last_message?.content || "Untitled session";

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void sendMessage();
    }
  };

  return (
    <div className="flex h-full min-h-[540px] flex-col">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] pb-4">
        <div>
          <p className="text-xs text-[var(--accent)] uppercase tracking-wide">
            AI
          </p>
          <h2 className="text-lg font-semibold">Conversation</h2>
        </div>
        <div className="flex flex-wrap items-center gap-2 max-w-full">
          <button
            type="button"
            onClick={() => setSessionsOpen(true)}
            className="btn-secondary inline-flex items-center gap-1.5 px-3 py-1 text-xs"
          >
            <PanelLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Sessions
          </button>
          <button
            onClick={clearSession}
            className="btn-secondary text-xs px-3 py-1"
          >
            New
          </button>
        </div>
      </div>

      <Sheet
        isOpen={sessionsOpen}
        onClose={() => setSessionsOpen(false)}
        title="AI sessions"
        width="max-w-sm"
      >
        <div className="space-y-2">
          {historyError ? (
            <div role="alert" className="alert-error">
              {historyError}
            </div>
          ) : (
            chatSessions.length === 0 && (
              <div className="rounded-md border border-dashed border-[var(--border)] p-4 text-sm text-muted">
                No saved conversations yet.
              </div>
            )
          )}
          {chatSessions.map((session) => (
            <button
              type="button"
              key={session.id}
              onClick={() => {
                setSessionsOpen(false);
                void loadSession(session.id);
              }}
              className={`w-full rounded-md border p-3 text-left text-sm transition-colors ${
                session.id === sessionId
                  ? "border-[var(--accent)] bg-[var(--accent-muted)]"
                  : "border-[var(--border)] bg-[var(--background-card)] hover:bg-[var(--background-muted)]"
              }`}
            >
              <div className="flex items-center gap-2">
                <MessageSquareText
                  className="h-4 w-4 text-muted"
                  aria-hidden="true"
                />
                <span className="min-w-0 truncate font-medium">
                  {sessionTitle(session)}
                </span>
              </div>
              <p className="mt-1 text-xs text-muted">
                {session.message_count ?? session.messages?.length ?? 0}{" "}
                messages
              </p>
            </button>
          ))}
        </div>
      </Sheet>

      {suggestions.length > 0 && (
        <div className="mt-4 flex flex-wrap gap-2">
          {suggestions.map((s) => (
            <button
              key={s}
              onClick={() => void sendMessage(s)}
              className="badge badge-muted hover:bg-[var(--accent-muted)] hover:text-[var(--accent)] transition-colors cursor-pointer"
            >
              {s}
            </button>
          ))}
        </div>
      )}

      {advisorSuggestions.length > 0 && (
        <AdvisorBrief
          suggestions={advisorSuggestions}
          compact
          className="mt-4"
        />
      )}

      {suggestionsDegraded && !suggestionsError && (
        <div
          role="status"
          data-testid="chat-suggestions-degraded-banner"
          className="mt-4 flex items-center justify-between gap-3 rounded-md border border-[var(--warning)]/40 bg-[var(--warning-muted)] px-3 py-2 text-xs text-[var(--foreground)]"
        >
          <span>{suggestionsDegraded}</span>
          <button
            type="button"
            onClick={() => void fetchSuggestions()}
            className="btn-secondary shrink-0 px-2 py-1 text-xs"
          >
            Retry
          </button>
        </div>
      )}

      {suggestionsError && (
        <div role="alert" className="mt-4 alert-error">
          {suggestionsError}
        </div>
      )}

      {!sessionsOpen && historyError && (
        <div role="alert" className="mt-4 alert-error">
          {historyError}
        </div>
      )}

      {error && <div className="mt-4 alert-error">{error}</div>}

      <div
        ref={scrollRef}
        aria-live="polite"
        className="mt-6 flex-1 space-y-4 overflow-y-auto pr-2"
      >
        {loadingHistory && messages.length === 0 && (
          <div className="flex items-center gap-2 text-sm text-muted py-2" role="status">
            <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
            <span>Loading chat history...</span>
          </div>
        )}
        {!loadingHistory && messages.length === 0 && (
          <div className="p-8 rounded-md border border-dashed border-[var(--border)] text-center text-sm text-muted">
            Ask a question about your reports, budgets, or reconciliation
            health.
          </div>
        )}
        {messages.map((m) => {
          const { body, disclaimer } = splitDisclaimer(m.content);
          const isAssistant = m.role === "assistant";
          const citations = isAssistant
            ? (m.citations ?? [])
                .map((citation) => ({
                  ...citation,
                  href: safeAdvisorHref(citation.href),
                }))
                .filter((citation) => citation.href !== "/")
            : [];
          const actions = isAssistant
            ? (m.actions ?? [])
                .map((action) => ({
                  ...action,
                  href: safeAdvisorHref(action.href),
                }))
                .filter((action) => action.href !== "/")
            : [];

          if (!isAssistant) {
            return (
              <div key={m.id} className="flex justify-end" data-testid="chat-bubble-user">
                <div className="max-w-[80%] rounded-2xl rounded-tr-xs bg-[var(--accent)] text-white px-4 py-2.5 shadow-xs">
                  <p className="text-sm whitespace-pre-wrap leading-relaxed">{body}</p>
                </div>
              </div>
            );
          }

          return (
            <div key={m.id} className="flex justify-start items-start gap-2.5" data-testid="chat-bubble-assistant">
              <div
                className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[var(--accent-muted)] border border-[var(--accent)]/30 text-[var(--accent)] shadow-2xs"
                aria-hidden="true"
              >
                <Bot className="h-4 w-4" />
              </div>
              <div className="max-w-[85%] rounded-2xl rounded-tl-xs border border-[var(--border)] bg-[var(--background-muted)] px-4 py-3 shadow-2xs">
                <MarkdownMessage content={body} />
                {m.streaming && (
                  <span className="mt-2 inline-flex items-center gap-1.5 text-xs text-[var(--accent)]">
                    <span className="inline-block h-1.5 w-1.5 animate-ping rounded-full bg-[var(--accent)]" />
                    Streaming...
                  </span>
                )}
                {disclaimer && (
                  <p className="mt-2 border-t border-[var(--border)]/60 pt-1.5 text-[10px] tracking-wide text-muted uppercase">
                    {disclaimer}
                  </p>
                )}
                {isAssistant && (citations.length > 0 || actions.length > 0) && (
                  <div className="mt-3 flex flex-col gap-2">
                    {citations.length > 0 && (
                      <div
                        className="flex flex-wrap gap-2"
                        aria-label="Answer citations"
                      >
                        {citations.map((citation) => (
                          <a
                            key={`${citation.source_ref}-${citation.href}`}
                            href={citation.href}
                            className="badge badge-info"
                          >
                            <span>{citation.label}</span>
                            <span className="ml-1 font-mono">
                              {citation.confidence_tier}
                            </span>
                          </a>
                        ))}
                      </div>
                    )}
                    {actions.length > 0 && (
                      <div
                        className="flex flex-wrap gap-2"
                        aria-label="Answer actions"
                      >
                        {actions.map((action) => (
                          <a
                            key={`${action.kind}-${action.href}`}
                            href={action.href}
                            className="btn-secondary text-xs"
                          >
                            {action.label}
                          </a>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>

      <div className="mt-4 rounded-xl border border-[var(--border)] bg-[var(--background-muted)]/70 p-2.5 shadow-2xs focus-within:border-[var(--accent)] focus-within:ring-1 focus-within:ring-[var(--accent)]/30 transition-all">
        <textarea
          ref={textareaRef}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          rows={2}
          placeholder="Ask about spending trends, reports, or reconciliation..."
          className="w-full resize-none bg-transparent px-1.5 py-1 text-sm outline-none placeholder:text-muted/70"
        />
        <div className="mt-1 flex items-center justify-between gap-3 px-1">
          <span className="text-[10px] text-muted">
            Enter to send, Shift+Enter for newline
          </span>
          <button
            type="button"
            onClick={() => void sendMessage()}
            disabled={isStreaming || !input.trim()}
            aria-label="Send"
            className="inline-flex h-7 w-7 items-center justify-center rounded-full bg-[var(--accent)] text-white shadow-xs transition-opacity hover:opacity-90 disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {isStreaming ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <ArrowUp className="h-3.5 w-3.5 stroke-[2.5]" />
            )}
          </button>
        </div>
      </div>
    </div>
  );
}
