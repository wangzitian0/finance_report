"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { MessageSquareText } from "lucide-react";

import { Badge } from "@/components/ui";
import type { BankStatement, BankStatementTransaction } from "@/lib/types";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { institutionLabel, statementDisplayTitle, statementStatus } from "@/lib/statusLabels";
import { apiOperationDownload } from "@/lib/api";
import { PENDING_CHAT_PROMPT_KEY } from "@/lib/advisor/chatStorage";

/** Hand one row to the chat, which opens with a question about it. */
export function AskAiButton({ text, amount, currency, moneyIn, on }: { text: string; amount: string; currency: string; moneyIn: boolean; on: string }) {
  const router = useRouter();
  const ask = () => {
    const prompt = `Please analyze this transaction: '${text}', amount: ${amount} ${currency} (${moneyIn ? "Income" : "Expense"}) on ${on}. What is the recommended accounting category and should it be considered a personal or business expense?`;
    try { sessionStorage.setItem(PENDING_CHAT_PROMPT_KEY, prompt); } catch { /* ignore */ }
    router.push("/chat");
  };
  return (
    <button type="button" onClick={ask} className="btn-ghost p-1 text-[var(--accent)]" title="Ask AI Assistant" aria-label={`Ask AI Assistant about ${text}`}>
      <MessageSquareText className="h-3.5 w-3.5" aria-hidden="true" />
    </button>
  );
}

/** The rows as they were read, for a file that is not in the books. */
export function ReadRowList({ rows, currency }: { rows: BankStatementTransaction[]; currency: string }) {
  return (
    <section aria-label="Transactions" className="card flex h-full min-h-0 flex-col overflow-hidden">
      <div className="card-header flex items-center justify-between gap-2">
        <h3 className="text-sm font-medium">Transactions</h3>
        <span className="text-xs text-muted">{rows.length} total</span>
      </div>
      <ul className="min-h-0 flex-1 divide-y divide-[var(--border)] overflow-y-auto">
        {rows.map((row) => {
          const rowCurrency = row.currency || currency;
          const moneyIn = row.direction === "IN";
          return (
            <li key={row.id} className="grid grid-cols-[1fr_auto_auto] items-center gap-x-3 gap-y-1 px-4 py-2 text-sm md:grid-cols-[5.5rem_1fr_8rem_auto]">
              <span className="col-span-3 text-muted md:col-span-1">{row.txn_date}</span>
              <span className="min-w-0 break-words">{row.description}</span>
              <span className={`whitespace-nowrap text-right font-medium ${moneyIn ? "text-[var(--success)]" : "text-[var(--error)]"}`}>{moneyIn ? "+" : "-"}{formatCurrencyLocale(row.amount, rowCurrency)}</span>
              <AskAiButton text={row.description} amount={row.amount} currency={rowCurrency} moneyIn={moneyIn} on={row.txn_date} />
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function StatementHeader({ statement, accountName, deleteLoading = false, onDelete, formatCode, formatPeriod }: {
  statement: BankStatement; accountName?: string; deleteLoading?: boolean; onDelete?: () => void; formatCode: (c?: string | null) => string; formatPeriod: (s?: string | null, e?: string | null, missing?: string) => string;
}) {
  const state = statementStatus(statement.status, statement.account_id);
  return (
    <div className="page-header flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
      <div className="flex-1 min-w-0 w-full">
        <div className="flex flex-wrap items-center gap-3 mb-2">
          <h1 className="page-title truncate">{statementDisplayTitle(statement)}</h1>
          <Badge variant={state.variant}>{state.label}</Badge>
          {statement.original_filename && <span data-testid="statement-original-filename-badge" className="inline-flex items-center rounded-md border border-[var(--border)] bg-[var(--background-muted)] px-2.5 py-0.5 text-xs font-medium text-[var(--foreground-muted)]">Source file: {statement.original_filename}</span>}
        </div>
        <p className="page-description">{institutionLabel(statement.institution)} • {accountName ? `${accountName} • ` : ""}{formatCode(statement.currency)} • {formatPeriod(statement.period_start, statement.period_end, statement.status === "parsing" ? "Parsing..." : undefined)}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {onDelete && <button type="button" onClick={onDelete} disabled={deleteLoading} className="btn-secondary text-[var(--error)] border-[var(--error)]/30 hover:bg-[var(--error-muted)] flex items-center gap-2" aria-label="Delete statement">Delete</button>}
      </div>
    </div>
  );
}

interface PdfPreviewPaneProps {
  /** Statement whose original document is streamed by the same-origin proxy. */
  statementId: string | null;
  /** Whether an uploaded document exists; avoids a guaranteed 404 fetch. */
  hasDocument?: boolean;
}

/** The upload types that the browser shows inline (`StatementUploader` accepts PDF, PNG, JPG and CSV). */
const INLINE_PREVIEW_EXTENSIONS = new Set(["pdf", "png", "jpg", "jpeg"]);

/**
 * True when the source file has an inline preview (#2647). A CSV export has none: the
 * transaction table shows its content, so the page shows no empty preview panel for it.
 */
export function hasInlinePreview(filename: string | null | undefined): boolean {
  const extension = (filename ?? "").split(".").pop()?.toLowerCase() ?? "";
  return INLINE_PREVIEW_EXTENSIONS.has(extension);
}

type PreviewState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "ready"; url: string; filename: string }
  | { status: "error" };

/**
 * Renders the statement's original document on the page of a file.
 *
 * #963: the document is fetched from the authenticated, same-origin
 * `/api/statements/{id}/document` endpoint (which carries the Bearer token) and
 * embedded as a `blob:` object URL. A raw iframe pointed at the cross-origin
 * object-storage URL is blocked by the CSP (`frame-src 'self' blob:`), and an
 * iframe GET cannot carry the bearer token anyway, so the blob approach is the
 * only one that both authenticates and satisfies the CSP.
 */
export function PdfPreviewPane({ statementId, hasDocument = true }: PdfPreviewPaneProps) {
  const [state, setState] = useState<PreviewState>({ status: "idle" });

  useEffect(() => {
    if (!statementId || !hasDocument) {
      setState({ status: "idle" });
      return;
    }
    let objectUrl: string | null = null;
    let cancelled = false;
    setState({ status: "loading" });

    apiOperationDownload("get_statement_document_statements__statement_id__document_get", { path: { statement_id: statementId } })
      .then(({ blob, filename }) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setState({ status: "ready", url: objectUrl, filename: filename || "statement.pdf" });
      })
      .catch(() => {
        if (!cancelled) setState({ status: "error" });
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [statementId, hasDocument]);

  const isExpanded = state.status === "ready" || state.status === "loading";

  return (
    <div className={`card flex flex-col min-h-0 ${isExpanded ? "h-full" : "h-auto"}`}>
      <div className="card-header flex items-center justify-between">
        <h3 className="text-sm font-medium">PDF Preview</h3>
        {state.status === "ready" && (
          <div className="flex items-center gap-3">
            <a href={state.url} download={state.filename} data-testid="pdf-download-link" className="text-xs text-[var(--accent)] hover:underline flex items-center gap-1">
              <span>Download PDF</span>
            </a>
            <a href={state.url} target="_blank" rel="noopener noreferrer" className="text-xs text-[var(--accent)] hover:underline flex items-center gap-1">
              <span>Open in new tab</span>
              <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
              </svg>
            </a>
          </div>
        )}
      </div>
      <div className={isExpanded ? "flex-1 p-4 min-h-0" : "p-4"}>
        {state.status === "ready" ? (
          /* #2107: Do not declare sandbox on the PDF iframe. In Chromium, any sandbox
             attribute disables browser plugins including internal PDFium, rendering
             ERR_BLOCKED_BY_CLIENT ("This page has been blocked by Chromium"). The blob URL
             is safe as it is fetched via authenticated same-origin API and governed by
             frame-src 'self' blob: CSP. */
          <iframe src={state.url} className="w-full h-full rounded border" title="Statement PDF preview" referrerPolicy="no-referrer" />
        ) : state.status === "error" ? (
          <div data-testid="pdf-fallback-container" className="w-full flex flex-col items-center justify-center gap-2 text-muted text-center py-4">
            <p className="text-sm">PDF preview could not be loaded</p>
            <p className="text-xs text-muted">The preview could not be rendered inline.</p>
          </div>
        ) : (
          <div className="w-full flex items-center justify-center text-muted py-4 text-sm">
            {state.status === "loading" ? "Loading PDF preview…" : "PDF preview not available"}
          </div>
        )}
      </div>
    </div>
  );
}
