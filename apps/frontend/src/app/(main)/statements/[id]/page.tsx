"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/components/ui/Toast";
import { LoadingState } from "@/components/ui";
import ConfirmDialog from "@/components/ui/ConfirmDialog";
import { useApiQuery } from "@/hooks/useApiQuery";
import { ApiError, apiOperation } from "@/lib/api";
import { apiOperationAllPages } from "@/lib/apiPages";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { ATTENTION_RETURN_HREF, ATTENTION_RETURN_LABEL, isAttentionOrigin } from "@/lib/workflow/attentionNavigation";
import { BankStatement, StatementRunHints, StatementRunKind, normalizeBankStatement } from "@/lib/types";
import { PARSING_POLL_MS, currencyCodeOrDash } from "@/lib/statusLabels";
import { formatPeriod } from "@/lib/date";
import { invalidateLedgerDerivedQueries } from "@/lib/queryClient";
import { INVALID_HINTS_MESSAGE, ParsingAttempts, RunAgainPanel, activeRunConflictMessage, isRunActive } from "@/components/statements/StatementRuns";
import { PdfPreviewPane, ReadRowList, StatementHeader, hasInlinePreview } from "@/components/statements/StatementView";
import { BookRowTable, useBookRows } from "@/components/statements/BookRows";

const PARSING_TIMEOUT_MS = 7 * 60 * 1000;

/** What the file prints in each currency, and what its rows lead to. */
function PrintedBalances({ balances }: { balances: NonNullable<BankStatement["balances"]> }) {
  if (balances.length === 0) return null;
  return (
    <section aria-label="Balances" className="mb-4 space-y-2">
      {balances.map((of) => (
        <dl key={of.currency} className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          {([["Opening", of.opening_balance, "Not printed"], ["Closing", of.closing_balance, "Not printed"], ["The rows lead to", of.rows_lead_to, "—"]] as const).map(([label, amount, missing]) => (
            <div key={label} className="card p-4">
              <dt className="text-xs text-muted">{label} ({of.currency})</dt>
              <dd className="mt-1 text-lg font-semibold">{amount == null ? missing : formatCurrencyLocale(amount, of.currency)}</dd>
            </div>
          ))}
        </dl>
      ))}
    </section>
  );
}

export default function StatementDetailPage() {
  const { showToast } = useToast();
  const params = useParams();
  const searchParams = useSearchParams();
  const queryClient = useQueryClient();
  const statementId = params.id as string;
  const fromAttention = isAttentionOrigin(searchParams);
  const returnHref = fromAttention ? ATTENTION_RETURN_HREF : "/upload";
  const returnLabel = fromAttention ? ATTENTION_RETURN_LABEL : "Back to Upload";

  const [statement, setStatement] = useState<BankStatement | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runAgainError, setRunAgainError] = useState<string | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [polling, setPolling] = useState(false);
  const [pollingStoppedReason, setPollingStoppedReason] = useState<string | null>(null);
  const [parsingStartTime, setParsingStartTime] = useState<number | null>(null);
  const mountedRef = useRef(false);
  const pollingRef = useRef(false);
  const consecutiveErrorsRef = useRef(0);
  const requestSequenceRef = useRef(0);
  const activeRequestRef = useRef<{ controller: AbortController; requestId: number } | null>(null);
  const bookRows = useBookRows(statementId, statement?.status === "approved").data?.items ?? [];

  const updatePolling = useCallback((enabled: boolean) => {
    pollingRef.current = enabled;
    setPolling(enabled);
  }, []);

  const fetchStatement = useCallback(async ({ supersede = false }: { supersede?: boolean } = {}) => {
    if (!mountedRef.current) return;
    if (activeRequestRef.current) {
      if (!supersede) return;
      activeRequestRef.current.controller.abort();
      activeRequestRef.current = null;
    }
    const controller = new AbortController();
    const requestId = ++requestSequenceRef.current;
    activeRequestRef.current = { controller, requestId };
    const ownsResult = () => mountedRef.current && !controller.signal.aborted && activeRequestRef.current?.requestId === requestId;

    try {
      const data = await apiOperation("get_statement_statements__statement_id__get", { path: { statement_id: statementId }, signal: controller.signal });
      if (!ownsResult()) return;
      if (!data) {
        setStatement(null);
        setError(null);
        updatePolling(false);
        return;
      }
      setStatement(normalizeBankStatement(data));
      setError(null);
      consecutiveErrorsRef.current = 0;
      if (data.status === "parsing") {
        updatePolling(true);
        setParsingStartTime((prev) => prev ?? Date.now());
      } else {
        // A file goes into the books while its run goes on: read until the statement shows it.
        updatePolling((data.status === "parsed" || data.status === "approved") && Boolean(data.active_run_kind));
        setParsingStartTime(null);
      }
    } catch (err) {
      if (!ownsResult()) return;
      const errorMessage = err instanceof Error ? err.message : "Failed to load statement";
      consecutiveErrorsRef.current += 1;
      if (pollingRef.current && consecutiveErrorsRef.current >= 3) {
        updatePolling(false);
        setPollingStoppedReason(`Auto-refresh stopped after 3 consecutive errors. Last error: ${errorMessage}`);
        showToast("Auto-refresh stopped due to repeated errors", "error");
      }
      setError(errorMessage);
    } finally {
      if (activeRequestRef.current?.requestId === requestId) {
        activeRequestRef.current = null;
        if (mountedRef.current) setLoading(false);
      }
    }
  }, [showToast, statementId, updatePolling]);

  const resumePolling = useCallback(() => {
    setPollingStoppedReason(null);
    consecutiveErrorsRef.current = 0;
    setParsingStartTime(Date.now());
    updatePolling(true);
    void fetchStatement();
  }, [fetchStatement, updatePolling]);

  useEffect(() => {
    mountedRef.current = true;
    setLoading(true);
    void fetchStatement();
    return () => {
      mountedRef.current = false;
      requestSequenceRef.current += 1;
      activeRequestRef.current?.controller.abort();
      activeRequestRef.current = null;
    };
  }, [fetchStatement]);

  useEffect(() => {
    if (!polling) return;
    const interval = setInterval(() => {
      if (parsingStartTime && Date.now() - parsingStartTime > PARSING_TIMEOUT_MS) {
        activeRequestRef.current?.controller.abort();
        activeRequestRef.current = null;
        requestSequenceRef.current += 1;
        updatePolling(false);
        setParsingStartTime(null);
        setPollingStoppedReason("Parsing has been running for over 7 minutes. It may be stuck. You can run the parse again.");
        showToast("Parsing appears stuck — stopped auto-refresh", "error");
        return;
      }
      void fetchStatement({ supersede: false });
    }, PARSING_POLL_MS);
    return () => clearInterval(interval);
  }, [polling, fetchStatement, parsingStartTime, showToast, updatePolling]);

  // The attempts load as soon as the statement has loaded, also while it parses: a statement that stays in
  // parsing shows the attempt that explains it. They refresh while a run is requested or running.
  const runsEnabled = Boolean(statement);
  const fetchRuns = () => apiOperationAllPages("list_statement_runs_statements__statement_id__runs_get", { path: { statement_id: statementId } });
  const { data: runsData } = useQuery({
    queryKey: ["statement-runs", statementId],
    queryFn: fetchRuns,
    enabled: runsEnabled,
    refetchInterval: (query) =>
      (query.state.data?.items ?? []).some(isRunActive) || statement?.status === "parsing"
        ? PARSING_POLL_MS
        : false,
  });
  const runs = runsData?.items;
  const hasActiveRun = Boolean(runs?.some(isRunActive));
  // A look run changes nothing of the file itself, so the person can still say its account while it goes on.
  const changesFile = Boolean(runs?.some((run) => run.kind !== "look" && isRunActive(run)));
  const lookActive = Boolean(runs?.some((run) => run.kind === "look" && isRunActive(run)));
  // A look run changes the answers of the rows too.
  const classifyActive = Boolean(runs?.some((run) => (run.kind === "classify" || run.kind === "look") && isRunActive(run)));
  const extractActive = Boolean(runs?.some((run) => run.kind === "extract" && isRunActive(run)));

  const accounts = useApiQuery(["accounts", "of-a-file"], "list_accounts_accounts_get", { query: { is_active: true } });
  const held = (accounts.data?.items ?? []).filter((account) => account.type === "ASSET" || account.type === "LIABILITY");

  const refresh = async () => {
    await fetchStatement({ supersede: true });
    void invalidateLedgerDerivedQueries(queryClient);
    void queryClient.invalidateQueries({ queryKey: ["statement-runs", statementId] });
  };

  // The end of a classify run changes the answers of the rows, and the file then enters the books.
  const wasClassifyingRef = useRef(false);
  useEffect(() => {
    if (wasClassifyingRef.current && !classifyActive) void refresh();
    wasClassifyingRef.current = classifyActive;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- refresh is new in each render; the run state is the trigger
  }, [classifyActive]);

  const wasExtractActiveRef = useRef(false);
  useEffect(() => {
    // A file that is in the books keeps its status while it is read again.
    if (wasExtractActiveRef.current && !extractActive && (statement?.status === "parsing" || statement?.status === "approved")) {
      void refresh();
    }
    wasExtractActiveRef.current = extractActive;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- refresh is new in each render; extract run completion drives statement refresh
  }, [extractActive, statement?.status]);

  const sayAccount = useMutation({
    mutationFn: (accountId: string) => apiOperation("update_statement_statements__statement_id__patch", { path: { statement_id: statementId }, body: { account_id: accountId } }),
    onSuccess: () => {
      showToast("Saved. Your reports are up to date.", "success");
      void refresh();
    },
    onError: (err) => showToast(err instanceof Error ? err.message : "Failed to set the account", "error"),
  });

  const runAgainMutation = useMutation({
    mutationFn: ({ kind, hints }: { kind: StatementRunKind; hints: StatementRunHints }) => apiOperation("create_statement_run_statements__statement_id__runs_post", { path: { statement_id: statementId }, body: { kind, hints } }),
    onMutate: () => setRunAgainError(null),
    onSuccess: (_run, { kind }) => {
      setParsingStartTime(null);
      setPollingStoppedReason(null);
      showToast(kind === "classify" ? "Classification started" : "Parsing started", "success");
      void invalidateLedgerDerivedQueries(queryClient);
      void queryClient.invalidateQueries({ queryKey: ["statement-runs", statementId] });
      return fetchStatement({ supersede: true });
    },
    onError: async (err) => {
      const conflict = err instanceof ApiError && err.status === 409;
      // Only a 409 with an `active_run_id` means that a run is in progress. Any other 409 says that the statement changed.
      const activeRunId = conflict ? (err.body as { active_run_id?: string } | null)?.active_run_id : undefined;
      // The 409 body holds the id of the run, not its kind. The page may not know the run yet: load the runs again.
      const activeRunKind = activeRunId
        ? await queryClient.fetchQuery({ queryKey: ["statement-runs", statementId], queryFn: fetchRuns, staleTime: 0 }).then(
            (fresh) => fresh.items.find((run) => run.id === activeRunId)?.kind,
            () => undefined,
          )
        : undefined;
      // A 422 body echoes the hints that the user typed. The page shows one fixed sentence, never that body.
      const invalid = err instanceof ApiError && err.status === 422;
      const message = conflict
        ? activeRunId
          ? activeRunConflictMessage(activeRunKind)
          : "The statement changed. Reload the page."
        : invalid
          ? INVALID_HINTS_MESSAGE
          : err instanceof Error ? err.message : "Failed to start the run";
      setRunAgainError(message);
      showToast(message, "error");
      // The load above already refreshed the runs when it found the run.
      if (conflict && activeRunKind === undefined) void queryClient.invalidateQueries({ queryKey: ["statement-runs", statementId] });
    },
  });
  const runAgain = async (kind: StatementRunKind, hints: StatementRunHints): Promise<boolean> => {
    try {
      await runAgainMutation.mutateAsync({ kind, hints });
      return true;
    } catch {
      return false;
    }
  };

  const handleDeleteStatement = async () => {
    setDeleteLoading(true);
    try {
      await apiOperation("delete_statement_statements__statement_id__delete", { path: { statement_id: statementId } });
      showToast("Statement deleted successfully", "success");
      void invalidateLedgerDerivedQueries(queryClient);
      if (typeof window !== "undefined") window.location.href = "/upload";
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Failed to delete statement", "error");
      setDeleteLoading(false);
      setDeleteDialogOpen(false);
    }
  };

  if (loading) return <div className="p-6"><LoadingState label="Loading statement" /></div>;
  if (!statement) {
    return (
      <div className="p-6">
        <div className="card p-8 text-center">
          {error ? (
            <>
              <h2 className="text-lg font-medium mb-2">Failed to load statement</h2>
              <p className="text-muted mb-4">{error}</p>
              <button type="button" onClick={() => { setLoading(true); void fetchStatement({ supersede: true }); }} className="btn-primary mr-3">Retry</button>
            </>
          ) : <p className="text-muted mb-4">Statement not found</p>}
          <Link href={returnHref} className={error ? "btn-secondary" : "btn-primary"}>{returnLabel}</Link>
        </div>
      </div>
    );
  }

  const canRunAgain = statement.status === "parsed" || statement.status === "approved" || statement.status === "rejected" || (statement.status === "parsing" && Boolean(pollingStoppedReason));
  const read = statement.status === "parsed" || statement.status === "approved";
  const quarantined = statement.quarantined_transactions ?? [];
  // A CSV source has no preview panel, and the table takes the full width (#2647).
  const showPreview = hasInlinePreview(statement.original_filename || statement.file_path);
  const hasDocument = Boolean(statement.file_path) && statement.status !== "parsing";

  // What a file says comes first. How it was read is below, unless it could not be read.
  const attempts = (canRunAgain || runs) && (
    <div className="mb-4 grid gap-4 lg:grid-cols-2">
      {runs && <ParsingAttempts runs={runs} />}
      {canRunAgain && <RunAgainPanel activeRun={hasActiveRun} pending={runAgainMutation.isPending} errorMessage={runAgainError} isCsv={/\.csv$/i.test(statement.original_filename || statement.file_path || "")} canClassify={statement.status === "parsed"} onRun={runAgain} />}
    </div>
  );

  return (
    <div className="p-6">
      <div className="mb-4">
        <Link href={returnHref} className="min-h-8 inline-flex items-center gap-1 py-1 text-sm text-muted hover:text-[var(--foreground)]">← {returnLabel}</Link>
      </div>
      {pollingStoppedReason && (
        <div className="mb-4 p-4 border border-[var(--error)]/30 bg-[var(--error-muted)] rounded-lg">
          <div className="font-medium text-[var(--error)] mb-1">Auto-refresh Stopped</div>
          <div className="text-sm text-[var(--foreground-muted)] mb-3">{pollingStoppedReason}</div>
          <button onClick={resumePolling} className="btn-secondary text-sm">Resume Auto-Refresh</button>
        </div>
      )}
      <StatementHeader statement={statement} accountName={held.find((account) => account.id === statement.account_id)?.name} deleteLoading={deleteLoading} onDelete={() => setDeleteDialogOpen(true)} formatCode={currencyCodeOrDash} formatPeriod={formatPeriod} />
      {classifyActive && (
        <div role="status" aria-live="polite" className="mb-4 card p-4 flex items-center gap-3">
          <div className="w-4 h-4 border-2 border-[var(--accent)] border-t-transparent rounded-full animate-spin" />
          <div className="text-sm text-muted">{lookActive ? "Looking at the pictures…" : "Classifying transactions…"}</div>
        </div>
      )}
      {error && <div className="mb-4 alert-error">{error}</div>}
      {polling && (
        <div className="mb-4 card p-4"><div className="flex items-center gap-3" role="status" aria-live="polite" aria-busy="true"><div className="w-5 h-5 border-2 border-[var(--accent)] border-t-transparent rounded-full animate-spin" /><div className="flex-1"><div className="text-sm font-medium text-[var(--accent)]">Parsing in progress…</div><div className="text-xs text-muted mt-0.5">AI is extracting transaction data. This may take up to 3 minutes.</div></div></div></div>
      )}
      {statement.status === "rejected" && (
        <div className="mb-4 p-4 border border-[var(--error)]/30 bg-[var(--error-muted)] rounded-lg">
          <div className="font-medium text-[var(--error)] mb-1">This file could not be read</div>
          {statement.validation_error && <div className="text-sm text-[var(--foreground-muted)] break-words">{statement.validation_error}</div>}
        </div>
      )}
      {read && statement.validation_error && (
        <div
          role="alert"
          data-testid="statement-validation-warning"
          className="mb-4 p-4 border border-[var(--warning)]/40 bg-[var(--warning-muted)] rounded-lg"
        >
          <div className="font-medium text-[var(--warning)] mb-1">About this file</div>
          <div className="text-sm text-[var(--foreground)] break-words">{statement.validation_error}</div>
        </div>
      )}
      {read && (
        <div className="mb-4 flex flex-wrap items-center gap-3 text-sm">
          <label htmlFor="file-account" className="text-muted">Account of this file</label>
          <select
            id="file-account"
            className="input py-1.5 text-sm min-w-[220px]"
            value={statement.account_id ?? ""}
            disabled={sayAccount.isPending || changesFile || accounts.isPending}
            onChange={(event) => sayAccount.mutate(event.target.value)}
          >
            <option value="" disabled>Say which account</option>
            {held.map((account) => <option key={account.id} value={account.id}>{account.name} ({account.currency})</option>)}
          </select>
          <Link href="/settings?tab=accounts" className="text-xs text-[var(--accent)] hover:underline">Add an account</Link>
        </div>
      )}
      {!read && attempts}
      {read && <PrintedBalances balances={statement.balances ?? []} />}
      {/* Only the desktop table beside a preview has a fixed height. Without a preview, and on a phone, the
          rows grow with the page. On a phone the rows come before the preview (#2647). */}
      <div data-testid="statement-side-by-side-workbench" className="grid grid-cols-1 xl:grid-cols-12 gap-6 items-start">
        {showPreview && <div className={`order-2 xl:order-1 xl:col-span-5 ${hasDocument ? "h-[480px] xl:min-h-[540px] xl:h-[600px]" : ""}`}><PdfPreviewPane statementId={statementId} hasDocument={hasDocument} /></div>}
        <div className={`order-1 min-w-0 xl:order-2 ${showPreview ? "xl:col-span-7 xl:min-h-[540px] xl:h-[600px]" : "xl:col-span-12"}`}>
          {bookRows.length > 0 ? (
            <BookRowTable rows={bookRows} />
          ) : statement.transactions.length === 0 && (statement.quarantined_transactions?.length ?? 0) > 0 ? (
            <div className="card overflow-hidden">
              <div className="border-b border-[var(--border)] bg-[var(--warning-muted)] px-4 py-3 text-sm">
                <p className="font-medium text-[var(--foreground)]">
                  Quarantined draft rows ({statement.quarantined_transactions?.length ?? 0})
                </p>
                <p className="text-xs text-muted mt-0.5">
                  These extracted rows are blocked from the ledger because balances or identities did not reconcile. Compare against the PDF and re-run with hints.
                </p>
              </div>
              <div className="overflow-x-auto max-h-[520px]">
                <table className="w-full text-sm">
                  <thead className="bg-[var(--background-muted)] text-left text-xs uppercase text-muted">
                    <tr>
                      <th className="px-3 py-2">#</th>
                      <th className="px-3 py-2">Date</th>
                      <th className="px-3 py-2">Description</th>
                      <th className="px-3 py-2 text-right">Amount</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {(statement.quarantined_transactions ?? []).map((row) => (
                      <tr key={row.source_row}>
                        <td className="px-3 py-2 text-xs text-muted">{row.source_row}</td>
                        <td className="px-3 py-2 whitespace-nowrap">{row.txn_date}</td>
                        <td className="px-3 py-2 break-words">{row.description}</td>
                        <td className="px-3 py-2 text-right whitespace-nowrap font-medium">
                          {row.direction === "OUT" ? "-" : "+"}{row.amount} {row.currency ?? statement.currency ?? ""}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <ReadRowList rows={statement.transactions} currency={statement.currency || "SGD"} />
          )}
        </div>
      </div>
      {read && <div className="mt-6">{attempts}</div>}
      <ConfirmDialog isOpen={deleteDialogOpen} title="Delete Statement" message="Are you sure you want to delete this statement? This action cannot be undone and will remove all associated parsed transactions and errors." confirmLabel="Delete" confirmVariant="danger" loading={deleteLoading} onConfirm={handleDeleteStatement} onCancel={() => setDeleteDialogOpen(false)} />
    </div>
  );
}
