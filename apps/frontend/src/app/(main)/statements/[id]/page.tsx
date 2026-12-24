"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/components/ui/Toast";
import { LoadingState } from "@/components/ui";
import ConfirmDialog from "@/components/ui/ConfirmDialog";
import { FlowStepBanner } from "@/components/workflow/WorkflowNotifications";
import { ApiError, apiOperation } from "@/lib/api";
import { apiOperationAllPages } from "@/lib/apiPages";
import { track, ANALYTICS_EVENTS } from "@/lib/observability/analytics";
import { ATTENTION_RETURN_HREF, ATTENTION_RETURN_LABEL, NEEDS_YOU_HREF, isAttentionOrigin, withAttentionSource } from "@/lib/workflow/attentionNavigation";
import { BankStatement, BrokerageImportResponse, StatementRunHints, StatementRunKind, normalizeBankStatement } from "@/lib/types";
import { PARSING_POLL_MS, canImportBrokerageStatement, currencyCodeOrDash } from "@/lib/statusLabels";
import { formatPeriod } from "@/lib/date";
import { invalidateLedgerDerivedQueries, invalidatePortfolioQueries } from "@/lib/queryClient";
import { APP_ROUTES } from "@/components/navigation";
import { INVALID_HINTS_MESSAGE, ParsingAttempts, RunAgainPanel, activeRunConflictMessage, isRunActive, noteProblem, normalizeNote } from "@/components/statements/StatementRuns";
import {
  PdfPreviewPane,
  hasInlinePreview,
  LowConfidenceReviewModal,
  BalanceIndicator,
  BrokerageImportResultBanner,
  ConflictResolutionDialog,
  MultiCaliberWorksheet,
  ReviewActionBar,
  SourceEnvelopeConfirmation,
  carriesAccountNumber,
  StatementHeader,
  TransactionTable,
  type EnvelopeDraft,
  type Transaction,
} from "@/components/statements/StatementReview";

const PARSING_TIMEOUT_MS = 7 * 60 * 1000;
const MISSING_FACT_LABELS: Record<string, string> = { institution: "institution", statement_currency: "statement currency", period: "statement period", balances: "opening and closing balances", transaction_currency: "transaction currency" };

export default function StatementDetailPage() {
  const { showToast } = useToast();
  const params = useParams();
  const router = useRouter();
  const searchParams = useSearchParams();
  const queryClient = useQueryClient();
  const statementId = params.id as string;
  const fromAttention = isAttentionOrigin(searchParams);
  const returnHref = fromAttention ? ATTENTION_RETURN_HREF : "/upload";
  const returnLabel = fromAttention ? ATTENTION_RETURN_LABEL : "Back to Upload";
  const statementHref = (id: string) => (fromAttention ? withAttentionSource(`/statements/${id}`) : `/statements/${id}`);

  const [statement, setStatement] = useState<BankStatement | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runAgainError, setRunAgainError] = useState<string | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [polling, setPolling] = useState(false);
  const [pollingStoppedReason, setPollingStoppedReason] = useState<string | null>(null);
  const [parsingStartTime, setParsingStartTime] = useState<number | null>(null);
  const [importResult, setImportResult] = useState<BrokerageImportResponse | null>(null);
  const [importError, setImportError] = useState<string | null>(null);
  const [importLoading, setImportLoading] = useState(false);
  const [approvedEntries, setApprovedEntries] = useState<number | null>(null);
  const [approveDialogOpen, setApproveDialogOpen] = useState(false);
  const [rejectDialogOpen, setRejectDialogOpen] = useState(false);
  const [conflictDialogOpen, setConflictDialogOpen] = useState(false);
  const [conflictsResolved, setConflictsResolved] = useState(false);
  const [economicReviewRequired, setEconomicReviewRequired] = useState(false);
  const [reviewingTxn, setReviewingTxn] = useState<Transaction | null>(null);
  const [envelopeDraft, setEnvelopeDraft] = useState<EnvelopeDraft>({
    accountId: "", currency: "", periodStart: "", periodEnd: "", openingBalance: "", closingBalance: "", rationale: "",
  });
  const mountedRef = useRef(false);
  const pollingRef = useRef(false);
  const consecutiveErrorsRef = useRef(0);
  const requestSequenceRef = useRef(0);
  const activeRequestRef = useRef<{ controller: AbortController; requestId: number } | null>(null);
  const approvedNow = approvedEntries !== null && statement?.status === "approved";
  const isParsed = statement?.status === "parsed";
  // The backend holds an approval while a hand-typed journal entry may already be one of the rows.
  const awaitsMatchDecision = Boolean(statement?.validation_error?.includes("match_pending"));
  const awaitsOnlyMatchDecision = statement?.validation_error === "Economic review required: match_pending";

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
        updatePolling(false);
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
    setEconomicReviewRequired(false);
    setConflictsResolved(false);
    setReviewingTxn(null);
    setApprovedEntries(null);
    setEnvelopeDraft({ accountId: "", currency: "", periodStart: "", periodEnd: "", openingBalance: "", closingBalance: "", rationale: "" });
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

  const reviewReady = Boolean(statement) && statement?.status !== "parsing";
  const { data: review, isLoading: reviewLoading, isError: reviewError, refetch: refetchReview } = useQuery({
    queryKey: ["statement-review", statementId],
    queryFn: () => apiOperation("get_statement_for_review_statements__statement_id__review_get", { path: { statement_id: statementId } }),
    enabled: reviewReady,
  });
  useEffect(() => {
    if (!review) return;
    setStatement((prev) => {
      const normalizedReview = normalizeBankStatement(review);
      if (!prev) return normalizedReview;
      return {
        ...prev,
        ...normalizedReview,
        transactions:
          normalizedReview.transactions.length > 0 || prev.transactions.length === 0
            ? normalizedReview.transactions
            : prev.transactions,
      };
    });
  }, [review]);
  const { data: pendingStatementsData } = useQuery({
    queryKey: ["pending-statements"],
    queryFn: () => apiOperationAllPages("list_pending_review_statements_pending_review_get"),
    enabled: isParsed,
  });
  const { data: conflicts } = useQuery({
    queryKey: ["statement-conflicts", statementId],
    queryFn: () => apiOperation("get_review_conflicts_statements__statement_id__conflicts_get", { path: { statement_id: statementId } }),
    enabled: isParsed,
  });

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
  // The classify run writes the answers of the rows. The approve waits for its end (#2994).
  const classifyActive = Boolean(runs?.some((run) => run.kind === "classify" && isRunActive(run)));
  const extractActive = Boolean(runs?.some((run) => run.kind === "extract" && isRunActive(run)));

  const pendingStatements = pendingStatementsData?.items || [];
  const duplicateCandidates = conflicts?.duplicates || [];
  const transferPairCandidates = conflicts?.transfer_pairs || [];
  const otherStatementMatches = conflicts?.other_statement_matches || [];
  const conflictCount = duplicateCandidates.length + transferPairCandidates.length + otherStatementMatches.length;
  const sourceMissingFacts = review?.source_missing_facts || [];
  const sourceEnvelopeReviewable = Boolean(review?.source_envelope_reviewable);
  const requiresEnvelopeConfirmation = isParsed && sourceEnvelopeReviewable && !review?.reviewed_envelope;
  const requiresOtherSourceReview = isParsed && !sourceEnvelopeReviewable && sourceMissingFacts.length > 0 && !review?.reviewed_envelope;
  const hasUnclassifiedPendingTxns =
    isParsed &&
    !classifyActive &&
    !requiresEnvelopeConfirmation &&
    !requiresOtherSourceReview &&
    (statement?.transactions ?? []).some(
      (t) =>
        (t.status ?? "pending") === "pending" &&
        !t.category &&
        !t.proposed_category &&
        !t.confidence &&
        !t.confidence_tier,
    );

  const needsCustodyAccountSelection = isParsed && (requiresEnvelopeConfirmation || (review?.account_id === null && !requiresOtherSourceReview));
  const { data: custodyAccountsData } = useQuery({
    queryKey: ["statement-review-custody-accounts", statementId],
    queryFn: async () => {
      const result = await apiOperation("list_accounts_accounts_get", { query: { is_active: true } });
      return {
        ...result,
        items: (result.items ?? []).filter((a) => !a.type || a.type === "ASSET" || a.type === "LIABILITY"),
      };
    },
    enabled: needsCustodyAccountSelection,
  });

  const isCreditCardStatement = useMemo(() => {
    const label = `${statement?.institution ?? ""} ${statement?.original_filename ?? ""}`.toLowerCase();
    if (/(credit[\s_-]?card|card statement|mastercard|visa|amex|american express|discover card)/.test(label)) {
      return true;
    }
    const open = Number(review?.opening_balance ?? statement?.opening_balance);
    const close = Number(review?.closing_balance ?? statement?.closing_balance);
    return Number.isFinite(open) && Number.isFinite(close) && open < 0 && close <= 0;
  }, [
    review?.closing_balance,
    review?.opening_balance,
    statement?.closing_balance,
    statement?.institution,
    statement?.opening_balance,
    statement?.original_filename,
  ]);

  const refreshAfterReview = async () => {
    await fetchStatement({ supersede: true });
    void queryClient.invalidateQueries({ queryKey: ["pending-statements"] });
    void queryClient.invalidateQueries({ queryKey: ["statement-review", statementId] });
    void queryClient.invalidateQueries({ queryKey: ["statement-runs", statementId] });
  };

  // The end of a classify run changes the answers of the rows, and its auto-approve can change the status.
  const wasClassifyingRef = useRef(false);
  useEffect(() => {
    if (wasClassifyingRef.current && !classifyActive) void refreshAfterReview();
    wasClassifyingRef.current = classifyActive;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- refreshAfterReview is new in each render; the run state is the trigger
  }, [classifyActive]);

  const wasExtractActiveRef = useRef(false);
  useEffect(() => {
    if (wasExtractActiveRef.current && !extractActive && statement?.status === "parsing") {
      void refreshAfterReview();
    }
    wasExtractActiveRef.current = extractActive;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- refreshAfterReview is new in each render; extract run completion drives statement refresh
  }, [extractActive, statement?.status]);

  // A 409 can mean that a run began elsewhere, in another tab or in the worker: the notice and the polling follow the runs.
  const refetchAfterConflict = (err: unknown) => {
    if (!(err instanceof ApiError && err.status === 409)) return;
    void queryClient.invalidateQueries({ queryKey: ["statement-runs", statementId] });
    void queryClient.invalidateQueries({ queryKey: ["statement-review", statementId] });
  };

  const approveMutation = useMutation({
    mutationFn: (variables: { autoFill?: boolean } | void) => apiOperation(
      "approve_statement_stage1_statements__statement_id__approvals_post",
      {
        path: { statement_id: statementId },
        body: {
          ...(envelopeDraft.accountId && !review?.account_id ? { account_id: envelopeDraft.accountId } : {}),
          create_account_if_missing: !review?.account_id && !envelopeDraft.accountId,
          auto_fill_default_categories: Boolean(variables?.autoFill),
          ...(review?.source_result_digest ? { expected_source_result_digest: review.source_result_digest } : {}),
        },
      },
    ),
    onSuccess: (result) => {
      setEconomicReviewRequired(false);
      const createdCount = result.journal_entries_created ?? 0;
      track(ANALYTICS_EVENTS.REVIEW_APPROVED, { statement_id: statementId });
      showToast(`Statement approved. ${createdCount} journal entries posted.`, "success");
      setApproveDialogOpen(false);
      setApprovedEntries(createdCount);
      void refreshAfterReview();
      if (fromAttention) router.push(ATTENTION_RETURN_HREF);
    },
    onError: (err) => {
      refetchAfterConflict(err);
      if (err instanceof ApiError && err.status === 409 && err.errorId === "economic_disposition_required") {
        setEconomicReviewRequired(true);
        setApproveDialogOpen(false);
        showToast(
          err.message.includes("match_pending")
            ? "A suggested match needs your decision before entries can be posted."
            : "Economic classification needs review before entries can be posted.",
          "error",
        );
        void refetchReview();
        return;
      }
      showToast(err instanceof Error ? err.message : "Failed to approve", "error");
    },
  });

  const envelopeMutation = useMutation({
    mutationFn: () => {
      if (!review?.source_result_digest) return Promise.reject(new Error("The source result is unavailable. Re-parse the statement before confirming it."));
      return apiOperation(
        "confirm_statement_review_envelope_statements__statement_id__review_envelopes_post",
        {
          path: { statement_id: statementId },
          body: {
            source_result_digest: review.source_result_digest,
            account_id: envelopeDraft.accountId,
            currency: envelopeDraft.currency,
            period_start: envelopeDraft.periodStart,
            period_end: envelopeDraft.periodEnd,
            opening_balance: envelopeDraft.openingBalance,
            closing_balance: envelopeDraft.closingBalance,
            rationale: envelopeDraft.rationale,
            ...(sourceMissingFacts.includes("institution") ? { institution: envelopeDraft.institution?.trim() } : {}),
          },
        },
      );
    },
    onSuccess: () => {
      showToast("Statement details confirmed. You can now continue the review.", "success");
      queryClient.invalidateQueries({ queryKey: ["statement-review", statementId] });
    },
    onError: (err) => {
      refetchAfterConflict(err);
      showToast(err instanceof Error ? err.message : "Failed to confirm source facts", "error");
    },
  });

  const createCustodyAccountMutation = useMutation({
    mutationFn: (name: string) =>
      apiOperation("create_account_accounts_post", {
        // Card or bank is a guess from the statement, so no nature is stated: a person confirms it (#3508).
        body: { name, type: isCreditCardStatement ? "LIABILITY" : "ASSET", currency: envelopeDraft.currency },
      }),
    onSuccess: async (account) => {
      await queryClient.invalidateQueries({ queryKey: ["statement-review-custody-accounts", statementId] });
      setEnvelopeDraft((current) => ({ ...current, accountId: account.id }));
      showToast(`Account "${account.name}" created and selected.`, "success");
    },
    onError: (err) => showToast(err instanceof Error ? err.message : "Failed to create account", "error"),
  });

  const rejectMutation = useMutation({
    mutationFn: (notes?: string) => apiOperation("reject_statement_stage1_statements__statement_id__rejections_post", { path: { statement_id: statementId }, body: { notes: notes || null } }),
    onSuccess: () => {
      showToast("Statement rejected", "success");
      setRejectDialogOpen(false);
      void refreshAfterReview();
      if (fromAttention) router.push(ATTENTION_RETURN_HREF);
    },
    // A 422 body echoes the note. The page shows one fixed sentence, never that body.
    onError: (err) => {
      refetchAfterConflict(err);
      showToast(err instanceof ApiError && err.status === 422 ? INVALID_HINTS_MESSAGE : err instanceof Error ? err.message : "Failed to reject", "error");
    },
  });
  const handleReject = (reason?: string) => {
    const note = normalizeNote(reason ?? "");
    const problem = noteProblem(note);
    if (problem) {
      showToast(problem, "error");
      return;
    }
    rejectMutation.mutate(note);
  };

  const resolveConflictsMutation = useMutation({
    mutationFn: () => apiOperation("resolve_review_conflicts_statements__statement_id__conflict_resolutions_post", { path: { statement_id: statementId }, body: {} }),
    onSuccess: () => {
      showToast("Confirmed as different transactions", "success");
      setConflictsResolved(true);
      setConflictDialogOpen(false);
      queryClient.invalidateQueries({ queryKey: ["statement-conflicts", statementId] });
    },
    onError: (err) => showToast(err instanceof Error ? err.message : "Failed to save the confirmation", "error"),
  });

  useEffect(() => {
    if (!conflicts?.resolved && conflictCount) setConflictDialogOpen(true);
  }, [conflictCount, conflicts?.resolved]);

  useEffect(() => {
    if (!review || !requiresEnvelopeConfirmation) return;
    const targetCurrency = (review.currency || statement?.currency || "").toUpperCase();
    const expectedType = isCreditCardStatement ? "LIABILITY" : "ASSET";
    const currencyMatches = targetCurrency
      ? (custodyAccountsData?.items ?? []).filter((a) => a.currency?.toUpperCase() === targetCurrency)
      : [];
    const typedMatches = currencyMatches.filter((a) => !a.type || a.type === expectedType);
    const matchingAccounts = typedMatches.length > 0 ? typedMatches : currencyMatches;
    const institution = statement?.institution?.trim().toLowerCase() ?? "";
    const number = review.account_last4;
    // A statement that states its number gets only an account that shows it: a guess books into another account.
    const autoAccount = review.account_id
      ? undefined
      : number
        ? matchingAccounts.find((a) => carriesAccountNumber(a.name, number) && a.name.toLowerCase().includes(institution))
        : (institution ? matchingAccounts.find((a) => a.name.toLowerCase().includes(institution)) : undefined) ??
          (matchingAccounts.length === 1 ? matchingAccounts[0] : undefined);
    setEnvelopeDraft((current) => ({
      institution: current.institution,
      accountId: review.account_id || current.accountId || autoAccount?.id || "",
      currency: review.currency || current.currency || "",
      periodStart: review.period_start || current.periodStart || "",
      periodEnd: review.period_end || current.periodEnd || "",
      openingBalance: review.opening_balance?.toString() || current.openingBalance || "",
      closingBalance: review.closing_balance?.toString() || current.closingBalance || "",
      rationale: current.rationale || "",
    }));
  }, [review, requiresEnvelopeConfirmation, custodyAccountsData?.items, statement?.currency, statement?.institution, isCreditCardStatement]);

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

  const handleBrokerageImport = async () => {
    setImportLoading(true);
    setImportError(null);
    setImportResult(null);
    try {
      const result = await apiOperation("import_brokerage_positions_portfolio_brokerage_imports_post", { body: { statement_id: statementId } });
      setImportResult(result);
      showToast("Brokerage positions imported successfully", "success");
      // The import changed the holdings and cleared a recorded failure: those reads are stale (#2648).
      void invalidatePortfolioQueries(queryClient);
      void invalidateLedgerDerivedQueries(queryClient);
    } catch (err) {
      const raw = err instanceof Error ? err.message : "Import failed";
      setImportError(raw.replace(/https?:\/\/\S+/g, "[URL]").replace(/s3:\/\/\S+/g, "[URL]"));
      showToast("Brokerage import failed", "error");
    } finally {
      setImportLoading(false);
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

  const canRunAgain = statement.status === "parsed" || statement.status === "rejected" || (statement.status === "parsing" && Boolean(pollingStoppedReason));
  const canImport = !importResult && (statement.status === "parsed" || statement.status === "approved") && canImportBrokerageStatement(statement);
  const validationResult = review?.balance_validation_result ?? null;
  const balanceValid = Boolean(validationResult?.closing_match);
  const hasUnresolvedConflicts = !(conflictsResolved || conflicts?.resolved) && conflictCount > 0;
  const approvalBlockedReason = hasActiveRun ? "Wait for the active run to end before approving this statement."
    : requiresEnvelopeConfirmation ? "Confirm the source facts before approving this statement."
    : requiresOtherSourceReview ? "This source has facts that a cash statement check cannot confirm."
    : hasUnresolvedConflicts ? "Review the possible duplicates before approval" : null;
  const currentIndex = pendingStatements.findIndex((s) => s.id === statementId);
  const prevId = currentIndex > 0 ? pendingStatements[currentIndex - 1].id : null;
  const nextId = currentIndex >= 0 && currentIndex < pendingStatements.length - 1 ? pendingStatements[currentIndex + 1].id : null;
  const returnTo = encodeURIComponent(`/statements/${statementId}`);
  // A CSV source has no preview panel, and the table takes the full width (#2647).
  const showPreview = hasInlinePreview(statement.original_filename || statement.file_path);
  const hasDocument = Boolean(statement.file_path) && statement.status !== "parsing";

  return (
    <div className="p-6">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <Link href={returnHref} className="min-h-8 inline-flex items-center gap-1 py-1 text-sm text-muted hover:text-[var(--foreground)]">← {returnLabel}</Link>
        {isParsed && pendingStatements.length > 0 && (
          <div className="flex items-center gap-2">
            <button onClick={() => prevId && router.push(statementHref(prevId))} disabled={!prevId} className="btn-ghost btn-sm disabled:opacity-30" title="Previous pending statement">← Prev</button>
            <span className="text-xs text-muted">{currentIndex + 1} / {pendingStatements.length}</span>
            <button onClick={() => nextId && router.push(statementHref(nextId))} disabled={!nextId} className="btn-ghost btn-sm disabled:opacity-30" title="Next pending statement">Next →</button>
          </div>
        )}
      </div>
      <div className="mb-6"><FlowStepBanner current="review" /></div>
      {pollingStoppedReason && (
        <div className="mb-4 p-4 border border-[var(--error)]/30 bg-[var(--error-muted)] rounded-lg">
          <div className="font-medium text-[var(--error)] mb-1">Auto-refresh Stopped</div>
          <div className="text-sm text-[var(--foreground-muted)] mb-3">{pollingStoppedReason}</div>
          <button onClick={resumePolling} className="btn-secondary text-sm">Resume Auto-Refresh</button>
        </div>
      )}
      <StatementHeader statement={statement} canImport={canImport} canDelete={true} importLoading={importLoading} deleteLoading={deleteLoading} onBrokerageImport={handleBrokerageImport} onDelete={() => setDeleteDialogOpen(true)} formatCode={currencyCodeOrDash} formatPeriod={formatPeriod} />
      {isParsed && !review && reviewLoading && (
        <div role="status" className="mb-4 text-xs text-muted text-right">
          Loading balance verification...
        </div>
      )}
      {isParsed && !review && reviewError && (
        <div
          role="alert"
          className="mb-4 rounded-lg border border-[var(--error)]/40 bg-[var(--error-muted)] p-3 flex items-center justify-between gap-3 text-sm"
        >
          <span>Failed to load balance verification and review actions.</span>
          <button
            type="button"
            onClick={() => void refetchReview()}
            className="btn-secondary text-xs shrink-0"
          >
            Retry
          </button>
        </div>
      )}
      {isParsed && classifyActive && (
        <div role="status" aria-live="polite" className="mb-4 card p-4 flex items-center gap-3">
          <div className="w-4 h-4 border-2 border-[var(--accent)] border-t-transparent rounded-full animate-spin" />
          <div className="text-sm text-muted">Classifying transactions…</div>
        </div>
      )}
      {isParsed && review && (
        <div className="mb-4 flex flex-wrap items-center justify-end gap-3">
          {!requiresEnvelopeConfirmation && !requiresOtherSourceReview && review.account_id === null && (
            <label htmlFor="custody-account" className="flex items-center gap-2 text-xs text-muted">
              <span>Custody account</span>
              <select
                id="custody-account"
                aria-label="Custody account"
                value={envelopeDraft.accountId}
                onChange={(e) => setEnvelopeDraft((current) => ({ ...current, accountId: e.target.value }))}
                className="input py-1.5 text-sm min-w-[220px]"
              >
                <option value="">Auto-create ({statement.institution || "Statement Account"})</option>
                {(custodyAccountsData?.items ?? [])
                  .filter(
                    (a) =>
                      !statement.currency ||
                      a.currency?.toUpperCase() === statement.currency.toUpperCase(),
                  )
                  .map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name} ({a.currency})
                    </option>
                  ))}
              </select>
            </label>
          )}
          <ReviewActionBar onApprove={() => setApproveDialogOpen(true)} onReject={() => setRejectDialogOpen(true)} actionLoading={approveMutation.isPending || rejectMutation.isPending} balanceValid={balanceValid} statementStatus={statement.status} approvalBlockedReason={approvalBlockedReason} onResolveConflicts={hasUnresolvedConflicts ? () => setConflictDialogOpen(true) : undefined} onReparse={() => void runAgain("extract", { keywords: [], note: null })} reparsePending={runAgainMutation.isPending} />
        </div>
      )}
      {awaitsMatchDecision && isParsed && (
        <section className="mb-4 rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-4">
          <h2 className="font-semibold text-[var(--foreground)]">A suggested match needs your decision</h2>
          <p className="mt-1 text-sm text-muted">A journal entry that you typed in may be the same payment as a row of this statement, so the statement is not approved yet. Accept or reject the suggestion, or void your entry, then approve again.</p>
          <div className="mt-3">
            <Link href={APP_ROUTES.RECONCILIATION_MATCHES} className="btn-primary inline-flex">Review suggested matches</Link>
          </div>
        </section>
      )}
      {(economicReviewRequired || hasUnclassifiedPendingTxns || (statement.issue_codes ?? []).includes("ECONOMIC_DISPOSITION_REQUIRED")) && !awaitsOnlyMatchDecision && isParsed && (
        <section className="mb-4 rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-muted)] p-4">
          <h2 className="font-semibold text-[var(--foreground)]">Transaction classifications need review</h2>
          <p className="mt-1 text-sm text-muted">These transactions need your confirmation before they can be posted into the journal. Auto-fill accepts the AI suggestion for each row and uses a general category for rows without one. A transfer or a card repayment is posted to the Processing account until the other side of the movement arrives. A loan payment goes to Loans Payable and a trade to Investments. A row in a foreign currency stays here for you. You can also review every row manually.</p>
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <button type="button" onClick={() => approveMutation.mutate({ autoFill: true })} disabled={approveMutation.isPending || hasActiveRun} className="btn-primary inline-flex items-center gap-2">{approveMutation.isPending ? "Approving..." : "Auto-Fill Default Categories & Approve"}</button>
            <Link href={`${NEEDS_YOU_HREF}&statement_id=${encodeURIComponent(statementId)}&return_to=${returnTo}#ai-suggestions`} className="btn-secondary inline-flex">Review AI suggestions</Link>
            <Link href={`/reconciliation?tab=unmatched&statement_id=${encodeURIComponent(statementId)}&return_to=${returnTo}`} className="btn-secondary inline-flex">Review transaction classifications</Link>
          </div>
        </section>
      )}
      {approvedNow && (
        <div className="mb-4 p-4 border border-[var(--success)]/30 bg-[var(--success-muted)] rounded-lg">
          <p className="font-medium text-[var(--success)]">Statement approved. {approvedEntries} journal entries created.</p>
          <div className="mt-2 flex items-center gap-2"><Link href="/journal" className="btn-secondary text-sm">View in Journal</Link><Link href="/reports" className="btn-secondary text-sm">Go to Reports</Link></div>
        </div>
      )}
      {importResult && <BrokerageImportResultBanner importResult={importResult} />}
      {importError && (
        <div className="mb-4 p-4 border border-[var(--error)]/30 bg-[var(--error-muted)] rounded-lg" data-testid="import-error-banner">
          <div className="font-medium text-[var(--error)] mb-1">Brokerage Import Failed</div>
          <div className="text-sm text-[var(--foreground-muted)] mb-3">{importError}</div>
          <button onClick={handleBrokerageImport} disabled={importLoading} className="btn-secondary text-sm">Retry Import</button>
        </div>
      )}
      {error && <div className="mb-4 alert-error">{error}</div>}
      {polling && (
        <div className="mb-4 card p-4"><div className="flex items-center gap-3" role="status" aria-live="polite" aria-busy="true"><div className="w-5 h-5 border-2 border-[var(--accent)] border-t-transparent rounded-full animate-spin" /><div className="flex-1"><div className="text-sm font-medium text-[var(--accent)]">Parsing in progress…</div><div className="text-xs text-muted mt-0.5">AI is extracting transaction data. This may take up to 3 minutes.</div></div></div></div>
      )}
      {statement.status === "rejected" && (
        <div className="mb-4 p-4 border border-[var(--error)]/30 bg-[var(--error-muted)] rounded-lg">
          <div className="font-medium text-[var(--error)] mb-1">Parsing Failed</div>
          {statement.validation_error && <div className="text-sm text-[var(--foreground-muted)] break-words">{statement.validation_error}</div>}
        </div>
      )}
      {statement.status === "parsed" && statement.validation_error && (
        <div
          role="alert"
          data-testid="statement-validation-warning"
          className="mb-4 p-4 border border-[var(--warning)]/40 bg-[var(--warning-muted)] rounded-lg"
        >
          <div className="font-medium text-[var(--warning)] mb-1">Source Review Warning</div>
          <div className="text-sm text-[var(--foreground)] break-words">{statement.validation_error}</div>
        </div>
      )}
      {(canRunAgain || runs) && (
        <div className="mb-4 grid gap-4 lg:grid-cols-2">
          {runs && <ParsingAttempts runs={runs} />}
          {canRunAgain && <RunAgainPanel activeRun={hasActiveRun} pending={runAgainMutation.isPending} errorMessage={runAgainError} isCsv={/\.csv$/i.test(statement.original_filename || statement.file_path || "")} canClassify={statement.status === "parsed"} onRun={runAgain} />}
        </div>
      )}
      {review && <BalanceIndicator openingBalance={review.opening_balance} closingBalance={review.closing_balance} validationResult={validationResult} currency={review.currency || "SGD"} />}
      {review && (
        <MultiCaliberWorksheet
          caliberObservations={review.caliber_observations}
          caliberReconciliation={review.caliber_reconciliation}
          statementStatus={statement.status}
          activeRun={hasActiveRun}
          reparsePending={runAgainMutation.isPending}
          onReextractPages={(pages) =>
            void runAgain("extract", {
              keywords: [],
              note: `Re-extract discrepancy pages: ${pages.join(", ")}`,
              target_pages: pages,
            })
          }
        />
      )}
      <SourceEnvelopeConfirmation requiresEnvelopeConfirmation={requiresEnvelopeConfirmation} requiresOtherSourceReview={requiresOtherSourceReview} sourceMissingFacts={sourceMissingFacts} missingFactLabels={MISSING_FACT_LABELS} envelopeDraft={envelopeDraft} onDraftChange={setEnvelopeDraft} custodyAccounts={custodyAccountsData?.items || []} onConfirm={() => envelopeMutation.mutate()} isPending={envelopeMutation.isPending} reviewedEnvelope={review?.reviewed_envelope} onCreateAccount={(name) => createCustodyAccountMutation.mutate(name)} isCreatingAccount={createCustodyAccountMutation.isPending} defaultAccountName={statement.institution ? `${statement.institution} ${statement.account_last4 ? `••${statement.account_last4}` : "account"}` : ""} accountNumber={statement.account_last4 ?? ""} />
      {/* Only the desktop table beside a preview has a fixed height. Without a preview, and on a phone, the
          rows grow with the page. On a phone the rows come before the preview (#2647). */}
      <div data-testid="statement-side-by-side-workbench" className="grid grid-cols-1 xl:grid-cols-12 gap-6 items-start">
        {showPreview && <div className={`order-2 xl:order-1 xl:col-span-5 ${hasDocument ? "h-[480px] xl:min-h-[540px] xl:h-[600px]" : ""}`}><PdfPreviewPane statementId={statementId} hasDocument={hasDocument} /></div>}
        <div className={`order-1 min-w-0 xl:order-2 ${showPreview ? "xl:col-span-7 xl:min-h-[540px] xl:h-[600px]" : "xl:col-span-12"}`}>
          {statement.transactions.length === 0 && (statement.quarantined_transactions?.length ?? 0) > 0 ? (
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
            <TransactionTable transactions={statement.transactions} currency={statement.currency || "SGD"} onSelectTransaction={setReviewingTxn} statementStatus={statement.status} />
          )}
        </div>
      </div>
      <LowConfidenceReviewModal isOpen={reviewingTxn !== null} onClose={() => setReviewingTxn(null)} transaction={reviewingTxn} currency={reviewingTxn?.currency || statement.currency || "SGD"} onSuccess={() => { void refreshAfterReview(); }} />
      <ConflictResolutionDialog isOpen={conflictDialogOpen} onClose={() => setConflictDialogOpen(false)} duplicateCandidates={duplicateCandidates} transferPairCandidates={transferPairCandidates} otherStatementMatches={otherStatementMatches} onResolve={() => resolveConflictsMutation.mutate()} isResolving={resolveConflictsMutation.isPending} />
      <ConfirmDialog isOpen={approveDialogOpen} onCancel={() => !approveMutation.isPending && setApproveDialogOpen(false)} onConfirm={() => approveMutation.mutate(hasUnclassifiedPendingTxns ? { autoFill: true } : undefined)} title="Approve Statement" message={(hasUnclassifiedPendingTxns ? "Transactions without a category will be filed under default categories. " : "") + (review?.account_id || envelopeDraft.accountId ? "This will approve the statement with balance validation. Proceed?" : "This will create and map an asset account for this statement, then approve it with balance validation. Proceed?")} confirmLabel="Approve" loading={approveMutation.isPending} />
      <ConfirmDialog isOpen={rejectDialogOpen} onCancel={() => !rejectMutation.isPending && setRejectDialogOpen(false)} onConfirm={handleReject} title="Reject Statement" message="Parsed transactions can't be edited. To fix a mis-parse, reject this statement with a reason. The reason guides the next parse, or run it again with hints on this page. This will mark the statement as rejected." confirmLabel="Reject" confirmVariant="danger" input={{ label: "Rejection Reason (optional)", placeholder: "Enter reason for rejection...", maxLength: 500 }} loading={rejectMutation.isPending} />
      <ConfirmDialog isOpen={deleteDialogOpen} title="Delete Statement" message="Are you sure you want to delete this statement? This action cannot be undone and will remove all associated parsed transactions and errors." confirmLabel="Delete" confirmVariant="danger" loading={deleteLoading} onConfirm={handleDeleteStatement} onCancel={() => setDeleteDialogOpen(false)} />
    </div>
  );
}
