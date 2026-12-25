"use client";

import { useState, type FormEvent } from "react";
import { formatDateTimeDisplay } from "@/lib/date";
import { humanizeIdentifier } from "@/lib/statusLabels";
import type { StatementRun, StatementRunHints, StatementRunKind } from "@/lib/types";

// The limits of the backend `RunHints` model (extraction/base/types.py). The server checks them again.
export const HINT_MAX_KEYWORDS = 20;
export const HINT_KEYWORD_MAX_LENGTH = 64;
export const HINT_NOTE_MAX_LENGTH = 500;

export const isRunActive = (run: StatementRun): boolean => run.state === "requested" || run.state === "running";

/** The message of the page for a 409 that names an active run. The body of the 409 holds the id of the run, not its kind. */
export const activeRunConflictMessage = (kind: StatementRun["kind"] | undefined): string =>
  `A ${kind === "classify" ? "classification run" : kind === "look" ? "look at the pictures" : "run"} is already in progress for this statement. Wait for it to end, then run again.`;

/** The message of the page for a 422: the response body echoes the hints, so the page never shows it. */
export const INVALID_HINTS_MESSAGE = "The hints are not valid. Check the keywords and the note.";

/**
 * U+2028 and U+2029 are line and paragraph separators, common in text that is pasted from a PDF. The backend
 * refuses them. The page turns a separator into its meaning: a new line in the note, a space in a keyword.
 */
export const normalizeNote = (text: string): string => text.replace(/[\u2028\u2029]/g, "\n");
const normalizeKeywordText = (text: string): string => text.replace(/[\u2028\u2029]/g, " ");

/** Split the keyword field on commas and new lines. Trim each keyword and drop the empty ones. */
export function parseKeywords(text: string): string[] {
  return normalizeKeywordText(text).split(/[,\n]/).map((keyword) => keyword.trim()).filter((keyword) => keyword.length > 0);
}

const INVALID_CHARACTERS_MESSAGE = "Keywords and the note cannot contain control characters.";

/** The backend rule: no control character (Cc) except those in `allowed`, and no U+2028 or U+2029. */
function hasForbiddenCharacter(text: string, allowed = ""): boolean {
  for (const character of text) {
    const code = character.codePointAt(0) ?? 0;
    const control = code <= 0x1f || (code >= 0x7f && code <= 0x9f);
    if ((control && !allowed.includes(character)) || code === 0x2028 || code === 0x2029) return true;
  }
  return false;
}

export function keywordProblem(keywords: string[]): string | null {
  if (keywords.length > HINT_MAX_KEYWORDS) return `Use at most ${HINT_MAX_KEYWORDS} keywords.`;
  if (keywords.some((keyword) => keyword.length > HINT_KEYWORD_MAX_LENGTH)) return `Each keyword has at most ${HINT_KEYWORD_MAX_LENGTH} characters.`;
  if (keywords.some((keyword) => hasForbiddenCharacter(keyword))) return INVALID_CHARACTERS_MESSAGE;
  return null;
}

/** A note may hold a new line and a tab, and no other control character. */
export function noteProblem(note: string): string | null {
  return hasForbiddenCharacter(note, "\n\t") ? INVALID_CHARACTERS_MESSAGE : null;
}

const STATE_TONE: Record<string, string> = {
  succeeded: "text-[var(--success)]",
  failed: "text-[var(--error)]",
  requested: "text-[var(--accent)]",
  running: "text-[var(--accent)]",
};

/** The outcome of a classify run that gave each asked row an answer (backend `ClassifyOutcome.CLASSIFIED`). */
const FULL_CLASSIFY_OUTCOME = "classified";

/**
 * The state word of one attempt. A classify run can end `succeeded` with rows that have no answer; its
 * outcome (for example `partial`) then replaces the state. Every other run shows its state.
 */
export function runStateKey(run: StatementRun): string {
  const partial = run.kind === "classify" && run.state === "succeeded" && run.outcome && run.outcome !== FULL_CLASSIFY_OUTCOME;
  return partial ? (run.outcome as string) : run.state;
}

export function ParsingAttempts({ runs }: { runs: readonly StatementRun[] }) {
  const newestFirst = [...runs].sort((a, b) => b.seq - a.seq);
  const [expandedRunIds, setExpandedRunIds] = useState<Record<string, boolean>>({});
  const toggleDebugSummary = (runId: string) =>
    setExpandedRunIds((prev) => ({ ...prev, [runId]: !prev[runId] }));
  return (
    <section aria-labelledby="parsing-attempts-heading" data-testid="parsing-attempts" className="card p-4">
      <h2 id="parsing-attempts-heading" className="font-semibold text-[var(--foreground)]">Parsing attempts</h2>
      {newestFirst.length === 0 ? (
        <p className="mt-2 text-sm text-muted">No attempt is recorded for this statement.</p>
      ) : (
        <ol className="mt-3 space-y-3">
          {newestFirst.map((run) => {
            const keywords = run.hints.keywords ?? [];
            const note = run.hints.note ?? "";
            const targetPages = run.hints.target_pages ?? [];
            const stateKey = runStateKey(run);
            const diagnostics = run.diagnostics;
            const isExpanded = Boolean(expandedRunIds[run.id]);
            return (
              <li key={run.id} data-testid={`parsing-attempt-${run.seq}`} className="border-t border-[var(--border)] pt-3 text-sm first:border-t-0 first:pt-0">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span className="font-medium">Attempt {run.seq}</span>
                  <span data-testid={`parsing-attempt-kind-${run.seq}`} className="font-medium">{humanizeIdentifier(run.kind)}</span>
                  <span className="text-muted">{humanizeIdentifier(run.actor_kind)} · {humanizeIdentifier(run.trigger)}</span>
                  <span data-testid={`parsing-attempt-state-${run.seq}`} className={`font-medium ${STATE_TONE[stateKey] ?? "text-muted"}`}>{humanizeIdentifier(stateKey)}</span>
                  <time dateTime={run.requested_at} className="text-xs text-muted">{formatDateTimeDisplay(run.requested_at)}</time>
                </div>
                {keywords.length > 0 && (
                  <ul aria-label={`Keywords of attempt ${run.seq}`} className="mt-1.5 flex flex-wrap gap-1.5">
                    {keywords.map((keyword, index) => (
                      <li key={`${keyword}-${index}`} className="rounded-full border border-[var(--border)] bg-[var(--background-muted)] px-2 py-0.5 text-xs">{keyword}</li>
                    ))}
                  </ul>
                )}
                {targetPages.length > 0 && (
                  <p className="mt-1 text-xs text-muted">Target pages: {targetPages.join(", ")}</p>
                )}
                {note && <p className="mt-1.5 whitespace-pre-wrap break-words text-muted">Note: {note}</p>}
                {run.kind !== "look" && keywords.length === 0 && !note && targetPages.length === 0 && <p className="mt-1 text-xs text-muted">No hints</p>}
                {run.kind === "look" && Boolean(run.tokens) && (
                  <p className="mt-1 text-xs text-muted">
                    Looked at the pictures: {run.named ?? 0} {run.named === 1 ? "row" : "rows"} named, {run.tokens?.toLocaleString("en-US")} tokens
                  </p>
                )}
                {run.error_code && <p className="mt-1 text-xs text-[var(--error)]">Error: {run.error_code}</p>}
                {diagnostics && (
                  <div className="mt-2">
                    <button
                      type="button"
                      aria-expanded={isExpanded}
                      onClick={() => toggleDebugSummary(run.id)}
                      className="text-xs font-medium text-muted underline underline-offset-2 hover:text-[var(--foreground)]"
                    >
                      Debug summary
                    </button>
                    {isExpanded && (
                      <dl className="mt-1.5 grid grid-cols-2 gap-x-4 gap-y-1 rounded border border-[var(--border)] bg-[var(--background-muted)] p-2 text-xs text-muted sm:grid-cols-3">
                        {diagnostics.modality && (
                          <div><dt className="font-medium text-[var(--foreground)]">Modality</dt><dd>{diagnostics.modality}</dd></div>
                        )}
                        {diagnostics.page_count != null && (
                          <div><dt className="font-medium text-[var(--foreground)]">Pages</dt><dd>{diagnostics.page_count}</dd></div>
                        )}
                        {diagnostics.batch_count != null && (
                          <div><dt className="font-medium text-[var(--foreground)]">Batches</dt><dd>{diagnostics.batch_count}</dd></div>
                        )}
                        {(diagnostics.pass_durations_ms?.length ?? 0) > 0 && (
                          <div><dt className="font-medium text-[var(--foreground)]">Pass ms</dt><dd>{diagnostics.pass_durations_ms?.join(", ")}</dd></div>
                        )}
                        {diagnostics.balance_gap && (
                          <div><dt className="font-medium text-[var(--foreground)]">Balance gap</dt><dd>{diagnostics.balance_gap}</dd></div>
                        )}
                        {(diagnostics.suspect_row_indices?.length ?? 0) > 0 && (
                          <div><dt className="font-medium text-[var(--foreground)]">Suspect rows</dt><dd>{diagnostics.suspect_row_indices?.join(", ")}</dd></div>
                        )}
                        {(diagnostics.rows_not_in_text_indices?.length ?? 0) > 0 && (
                          <div><dt className="font-medium text-[var(--foreground)]">Rows missing from text</dt><dd>{diagnostics.rows_not_in_text_indices?.join(", ")}</dd></div>
                        )}
                        {diagnostics.failure_code && (
                          <div><dt className="font-medium text-[var(--foreground)]">Failure code</dt><dd>{diagnostics.failure_code}</dd></div>
                        )}
                        {(diagnostics.issue_codes?.length ?? 0) > 0 && (
                          <div className="col-span-full"><dt className="font-medium text-[var(--foreground)]">Issue codes</dt><dd>{diagnostics.issue_codes?.join(", ")}</dd></div>
                        )}
                      </dl>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

const RUN_KINDS: { value: StatementRunKind; label: string }[] = [
  { value: "extract", label: "Extract again" },
  { value: "classify", label: "Classify again" },
];

export function RunAgainPanel({ activeRun, pending, errorMessage, isCsv, canClassify, onRun }: {
  activeRun: boolean;
  pending: boolean;
  errorMessage: string | null;
  /** A CSV parse sends no prompt, so the backend refuses extraction hints for it: classify is the default. */
  isCsv: boolean;
  /** Only a parsed statement can be classified again. */
  canClassify: boolean;
  /** Start the run. Resolve true when it started: the panel then clears its fields. */
  onRun: (kind: StatementRunKind, hints: StatementRunHints) => Promise<boolean>;
}) {
  const [chosen, setChosen] = useState<StatementRunKind>(isCsv ? "classify" : "extract");
  const kind = canClassify ? chosen : "extract";
  const [keywordText, setKeywordText] = useState("");
  const [note, setNote] = useState("");
  const keywords = parseKeywords(keywordText);
  const normalizedNote = normalizeNote(note);
  // Only a parse reads hints. A classify run asks about the payers that nobody has named yet.
  const takesHints = kind === "extract";
  const hints: StatementRunHints = takesHints
    ? { keywords, note: normalizedNote.trim() ? normalizedNote : null }
    : { keywords: [], note: null };
  const problem = takesHints ? (keywordProblem(keywords) ?? noteProblem(normalizedNote)) : null;
  const disabled = activeRun || pending || problem !== null;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (disabled) return;
    const started = await onRun(kind, hints);
    if (started) {
      setKeywordText("");
      setNote("");
    }
  };

  return (
    <form onSubmit={submit} aria-labelledby="run-again-heading" data-testid="run-again-panel" className="card p-4">
      <h2 id="run-again-heading" className="font-semibold text-[var(--foreground)]">Run again</h2>
      <p className="mt-1 text-sm text-muted">
        {takesHints
          ? "Add keywords or a note to guide the next parse. The result still passes the same checks."
          : "Ask the AI again about the payers that nobody has named yet."}
      </p>
      {canClassify && (
        <fieldset className="mt-3 flex flex-wrap gap-4 text-sm">
          <legend className="sr-only">What to run again</legend>
          {RUN_KINDS.map(({ value, label }) => (
            <label key={value} className="inline-flex items-center gap-2">
              <input type="radio" name="run-again-kind" value={value} checked={kind === value} onChange={() => setChosen(value)} />
              {label}
            </label>
          ))}
        </fieldset>
      )}
      {takesHints && (
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <label className="block text-sm">
            <span className="mb-1.5 block font-medium">Keywords</span>
            <textarea
              value={keywordText}
              onChange={(event) => setKeywordText(event.target.value)}
              rows={3}
              placeholder="interest, FX fee"
              aria-describedby="run-again-keyword-help"
              className="input w-full resize-none"
            />
            <span id="run-again-keyword-help" className="mt-1 block text-xs text-muted">
              Separate with commas or new lines. Up to {HINT_MAX_KEYWORDS} keywords of {HINT_KEYWORD_MAX_LENGTH} characters.
            </span>
          </label>
          <label className="block text-sm">
            <span className="mb-1.5 block font-medium">Note</span>
            <textarea
              value={note}
              onChange={(event) => setNote(event.target.value)}
              rows={3}
              maxLength={HINT_NOTE_MAX_LENGTH}
              placeholder="What should the parser look at?"
              className="input w-full resize-none"
            />
            <span className="mt-1 block text-xs text-muted">{note.length} / {HINT_NOTE_MAX_LENGTH}</span>
          </label>
        </div>
      )}
      {problem && <p role="alert" className="mt-2 text-sm text-[var(--error)]">{problem}</p>}
      {activeRun && <p role="status" className="mt-2 text-sm text-muted">A run is in progress. You can run again when it ends.</p>}
      {errorMessage && <p role="alert" className="mt-2 text-sm text-[var(--error)]">{errorMessage}</p>}
      <div className="mt-3">
        <button type="submit" disabled={disabled} data-testid="run-again-submit" className="btn-primary disabled:cursor-not-allowed disabled:opacity-50">
          {pending ? "Starting..." : "Run again"}
        </button>
      </div>
    </form>
  );
}
