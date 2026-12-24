# `extraction` — statement parsing bounded context

> Owned spec for document upload, OCR/LLM parsing, reviewed envelopes, and statement-run orchestration. Conforming implementation: [`apps/backend/src/extraction/`](../../apps/backend/src/extraction/). Audit case registry: [`audit-failed-cases.yaml`](./audit-failed-cases.yaml). See also: `common/ledger/readme.md#decimal-rule`, `common/ledger/readme.md#async-tx-boundary`, `common/reconciliation/readme.md#thresholds`.

## Overview

- PDF/image extraction uses the multimodal role (`LLM_MULTIMODAL_MODEL`, defaulted by `src.config.DEFAULT_LLM_MODEL`); CSV/text structuring uses `LLM_SMALL_MODEL`. No model names are hardcoded here, and there is no fallback model chain.
- **Vision-first multi-caliber extraction (`#3302`):** PDFs render in lazy 3-page batches (`PDF_VISION_MAX_PAGES`) without native text-layer short-circuiting (`pdf_text_layer.py` retired). A page that is a scan (pictures cover half of it or more) is drawn at 2.5x from the first reading, other pages and pages larger than A3 at 1.6x; a page over its share of the byte bound is drawn smaller. Each parse runs independent calibers concurrently (`ExtractionCaliber.HEADER_SUMMARY` + `ExtractionCaliber.LINE_ITEMS`, plus `ExtractionCaliber.PAGE_CHECKPOINTS` on >3-page non-brokerage PDFs), persists each caliber snapshot into `statement_extraction_results`, and reconciles them with V1 pure verifier [`caliber_reconciler.py`](../../apps/backend/src/extraction/base/caliber_reconciler.py) after normalizing credit-card positive balance-owed coordinates (`is_credit_card`) via `normalize_caliber_observation_pair`. Any mathematical contradiction targets failing pages for 2.5x high-DPI `ExtractionCaliber.TARGETED_PAGE` re-extraction (or manual rerun via `RunHints.target_pages`) and triggers full re-extraction only when `verdict.should_retry_full_extraction` is true (`header_closing_match is False`, `header_vs_rows_meta_match is False`, or `chain_break_index is not None`); unprinted-balance statements without breaks avoid redundant fallback passes and hold non-destructively at `PARSED`/`PENDING_REVIEW` (`_llm_led_gate.py` draft clearing retired).
- **Page row counts are the weakest evidence:** only the checkpoints of the pages that a call received are kept (`scoped_page_checkpoints`, keyed `page` or `page_number`), and a reply whose entries name none of those pages is not agreement. A row-count break adds its page to the targeted re-read and never narrows it. When the first read and the re-read find the same number of rows on a page, that count outvotes the checkpoint (`confirmed_count_pages`): the balances are still checked and the account can be bound, but the statement is never an auto-approve candidate (`outvoted_count_pages`).
- **Check feedback loop (#2964):** each pass of a bank statement gives one reading for each account. `document_findings` (`base/findings.py`) returns one typed `Finding` for each failed check (`no_rows`, `missing_fact`, `row_invalid`, `balance_mismatch`), feeding the bounded `check_feedback_block` across up to `AI_EXTRACT_MAX_ATTEMPTS` (default 3) passes before surfacing remaining findings in Stage-1 review (`source_text` text-layer checks are retired under `#3302`).

## Statement ingestion application boundary

- `StatementIngestionUseCase` owns load -> extract -> persist -> promote/review -> posting across API and Prefect workers.
- Upload atomically stores object bytes, creates `UploadedDocument` (ODS) keyed by `(user_id, file_hash)` via savepoint race recovery, binds `StatementSummary` (DWD), and enqueues an extract `StatementRun`.
- `DELETE /statements/{id}` retires (`RETIRED`) the statement and releases only transactions no longer owned by an active/approved statement (`release_transaction_dispositions` -> `VOID` entries under user advisory lock) while preserving stored artifacts and audit lineage.

## Extraction Result And Economic Disposition

- `StatementExtractionResult` persists solely in `statement_extraction_results`; `StatementSummary.extraction_metadata` stores lightweight scalar flags (`is_brokerage`, `result_id`, and `artifact_provenance`) without duplicating the full payload (`compose_statement_list_item_response` reads `is_brokerage`).
- `DispositionPolicy` consumes typed `IntentProposal`, reviewed counter-account, and active reconciliation transfers (`accepted` matches outrank proposals) to produce balanced ledger commands under `StatementDispositionPolicySnapshot`.
- `auto_accept_ai_suggestions` (default enabled under `AUTO_ACCEPT_AI_SUGGESTIONS`) applies score `>= 60` proposals or routes fallback rows to General Income/Expense (`UNCLASSIFIED`), holding ambiguous transfers/investments in suspense; with auto-accept off, rows in `60-84` remain drafts until one-click/manual approval.
- Background classification runs asynchronously as a `classify` `StatementRun` (180s phase deadline; at most 50 rows/batch, 4 parallel batches) with separate sessions per phase so no DB transaction or policy lock is held across LLM calls (`#3028`). A model call happens only inside a `classify` run: the approve and the one-click fill ask no model, and a row without an answer posts to the General account (`#2994`).

## Upload-First Product Contract

- Bank and brokerage statements are `supported`; CSV exports, ESOP/RSU, property, liability, and manual records are `manual_trusted`; settlement notes are `gap`.

## SourceCapability Registry

- Source support status maps from [`source_capability.py`](../../apps/backend/src/extraction/base/source_capability.py).

## Data Models

- **Vocabulary** (`src/extraction/base/source_vocabulary.py`): `DocumentType`, `DocumentStatus`, `TransactionDirection`, `BankStatementStatus`, `Stage1Status` (`RuleType` and `ClassificationStatus` moved to `reconciliation`).
- **ODS (`UploadedDocument`) & DWD (`AtomicTransaction`, `AtomicPosition`, `StatementSummary`)**: immutable atomic facts keyed by custody scope (`AtomicTransactionIdentity`) and per-currency balance containers (`currency_balances` reconciled independently via [per-currency balance reconciliation](../reconciliation/readme.md#per-currency-balance-reconciliation)).
- **Reviewed envelope (`ReviewedStatementEnvelope`)**: append-only `POST /api/statements/{id}/review-envelopes` decision filling absent institution/custody/currency/period/balance facts without mutating source extractions. A transaction-ledger source without an institution keeps its rows with `institution` NULL and the missing fact `institution`; the confirmation must state the institution and never replaces an institution that the source states (#3167). A position snapshot without an institution is rejected.
- **Consolidated multi-account PDFs (`#2983`, `#2987`):** `split_paged_extractions_by_account` preserves `_is_paged_meta` isolation across nested `"accounts"` parts so cover-summary metadata never spawns 0-row ghost slices, folds continuous or misread-suffix continuation sub-accounts cleanly, and `split_multi_account_extraction` partitions multi-account payloads into `1..N` sibling `StatementSummary` rows (`(user_id, file_hash, sub_account_key)`) under one `UploadedDocument` with independent custody binding, balance validation, trace records, and classify runs.
- **Read-only relational lineage & `UC-12` receipt capture (`#3302`, `#3320`):** `evidence_nodes`/`evidence_edges` sidecar tables are retired from application reads/writes and held as write-blocked Expand/Contract Step 1 tombstones (`retired_evidence_graph.py`) pending two-step physical drop; `data/relational_lineage.py` (`load_evidence_lineage`) reconstructs document-to-journal lineage directly from `UploadedDocument`, `AtomicTransactionSourceDocument`, `StatementSummary`, and `JournalEntry`. Each `source_document` node names a `statement_id` (the statement of an account that the graph's journal lines use; never a retired one), so a report amount leads to the statement page and the original file (`UC-48`). Mobile receipt/screenshot capture (`/upload?mode=receipt`) uploads PNG/JPG/PDF receipts through `StatementUploader` to `POST /api/statements`.
- **Package interface**: `resolve_statement_contribution()` and `list_statement_contributions()` publish `ResolvedStatementContribution` with `TraceDecisionRef` (`authoritative` vs `unproven`) for reporting. `reviewed_intents_by_anchor()` returns the economic intent behind each statement posting anchor, for cash-flow classification.

## <a id="confidence-scoring"></a>Confidence Scoring

- Multi-channel evidence combination (`compute_confidence_breakdown` in `extraction/base/validation.py`): active independent channels combine as `1 - prod(1 - p_k)`.

| Channel | Reliability (`p_k`) | Condition |
|---|---|---|
| Printed balance equation (`A1 + sum(B) == A2`) | `0.75` | Printed opening and closing balances present and balanced (`#3112`: never self-derived from row 1) |
| Multi-caliber / CSV proof | `0.85` | Multi-caliber PDF reconciliation (`caliber_verdict.agreed`) or declared CSV balances (`extension/service.py`) |
| Split header vs rows check | `0.45` | Independent header/balance call agrees with row-extraction call |
| Running balance progression | `0.35 * ratio` | Consecutive `balance_after` steps reconcile within tolerance |

- `>= 85`: eligible for auto-accept only after printed balance validation, independent source proof (`source_verified=True`), custody mapping, and the check of [days that another statement covers](#shared-days) pass.
- Image uploads are correlation-capped (`<= 80`) and routed to `parsed` (`pending_review`, `#2918`).
- Missing printed opening/closing balances (`balance_proof_available=False`) force `balance_validated=None` and cap confidence at `<= 59`, requiring explicit Stage-1 confirmation or reviewed envelope without fabricating opening/closing balances (`#3112`).
- Brokerage under-extraction (`< 2` txns) is capped at `UNDER_EXTRACTION_SCORE_CAP` (`60`).

## API Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/statements` | Upload document and enqueue extract run (`202`) |
| `GET` | `/api/statements` | List statements with fixed SQL budget (empty nested transactions) |
| `GET` | `/api/statements/{id}` | Statement detail with transactions |
| `GET` | `/api/statements/{id}/review` | Statement Stage-1 review payload with balance validation, `source_result_digest`, `caliber_observations`, and `caliber_reconciliation` |
| `DELETE` | `/api/statements/{id}` | Retire statement (`RETIRED`) and release unowned transaction dispositions |
| `GET` | `/api/statements/pending-review` | Statements awaiting Stage 1 review |
| `GET` | `/api/statements/coverage` | Per-account confirmed source date and continuity issues |
| `GET` | `/api/statements/classification-suggestions` | Pending classification suggestions in 60-84 review band |
| `POST` | `/api/statements/classification-feedback` | Submit accept/reject/edit feedback on a classification suggestion |
| `POST` | `/api/statements/corrections` | Record user transaction category correction for feedback learning |
| `GET` | `/api/statements/correction-loop/replay` | Replay held-out correction corpus effect on confidence metric |
| `POST` | `/api/statements/{id}/review-envelopes` | Version-pinned reviewer envelope confirmation |
| `POST` | `/api/statements/{id}/approvals` | Stage 1 approve + balance-chain check + posting |
| `POST` | `/api/statements/{id}/rejections` | Stage 1 reject (optionally triggers extract rerun) |
| `POST`/`GET` | `/api/statements/{id}/runs` | Start or list `StatementRun` attempts (`extract` / `classify`) |
| `GET` | `/api/statements/evidence-lineage` | Trace evidence lineage across source documents, statements, ledger, and reports |

## Brokerage Position Import

- Broker documents (IBKR, Moomoo, Futu, Fidelity, Charles Schwab, Pershing, Vanguard, E\*TRADE, TD Ameritrade, Saxo, Tiger Brokers) route to `BROKERAGE_POSITIONS_PROMPT` before the model call (`extension/brokerage_positions.py`); `portfolio` owns the `AtomicPosition` + `ManagedPosition` DB import orchestrator (`BrokeragePositionImportService` in `portfolio/extension/brokerage_import.py`) via `POST /api/portfolio/brokerage-imports`.
- Brokerage PDF parses extract vision-first via `BROKERAGE_POSITIONS_PROMPT`, and consolidated brokerage merges permit multiple subaccount suffixes (`allow_multiple_accounts=True`).
- Import failures persist non-destructively in `extraction_metadata["brokerage_import_failure"]` (`record_brokerage_import_failure` / `clear_brokerage_import_failure`). Missing snapshot dates, zero extracted positions (`brokerage_positions_missing`), or out-of-range/non-ISO-4217 values return HTTP 422 (`brokerage_snapshot_date_missing`, `brokerage_positions_missing`, `brokerage_position_out_of_range`).

## Credit Card Liability Custody

- One custody account per source identity: a new account is named `<institution> ••<last4>`, and every lookup also accepts the older `<institution> *<last4>` (`custody_account_names`). All paths hold the identity lock (`bank-custody:`) while they resolve or create. A custody binding creates in the caller's transaction and adopts an unbound `AUTO-BANK` / `AUTO-CARD` account of these names, never one that a user typed. Statement paths without a binding use `get_or_create_custody_account`.
- Credit card statements (`is_credit_card_statement` via PDF billing markers forwarded from `ExtractionService._looks_like_credit_card_pdf`, card metadata markers, or `opening_balance < 0` with `closing_balance <= 0`) bind `AUTO-CARD` `AccountType.LIABILITY` accounts instead of `AUTO-BANK` `ASSET` accounts.
- `statement_balance_to_ledger_amount` negates statement debt balances into positive credit-normal `LIABILITY` ledger positions, and `resolve_cash_flow_custody_ids` returns `frozenset()` when approved statements exist only on non-cash `LIABILITY` / position-snapshot accounts (`None` only when zero custody/approved statements exist), while `list_active_custody_accounts` limits `/statements/coverage` to active `ASSET`/`LIABILITY` accounts and `_resolve_statement_summary` resolves both `BANK_STATEMENT` and `BROKERAGE_STATEMENT` custody links.

## Statement run

- `statement_runs` tracks every `extract` and `classify` attempt (`requested -> running -> succeeded | failed | cancelled`) with partial unique index `uq_statement_runs_one_active` guaranteeing at most one active run per statement (`409` with `active_run_id`).
- State transitions go exclusively through conditional updates in `extension/statement_runs.py`, emitting `TraceRecord` events under `statement:{statement_id}:run:{run_id}`.
- `start_user_extract_run` locks the statement `FOR NO KEY UPDATE` (`key_share=True`) before inserting a run; `reap_stale_runs` fails stale `requested` (`claim_timeout`) or `running` (`heartbeat_lost`) runs after 5 minutes. Frontend `PARSING_TIMEOUT_MS` (7 minutes) exceeds this reaper window, and `scripts/prefect_worker_entrypoint.sh` bounds concurrent process flow runs via `--limit` (default `2`).
- Completed extraction runs record non-null `resolved_model_id` and a model-agnostic `artifact_dependency_digest` (`extraction_artifact_dependency_digest` over source hash, preprocess version, pinned prompt fingerprint, schema version, normalizer version, and hints) under `extraction_metadata["artifact_provenance"]`; consolidated multi-account siblings also record their own `EXTRACT` run with `auto_approve_candidate` and `artifact_provenance`.
- High-confidence statements (`auto_approve_candidate=True`) approve and finish their `classify` run atomically in one transaction (`approve_statement_workflow(..., ignore_run_id=run_id)`). A statement that holds a transaction released by a user's void is not approved automatically ([rule](../reconciliation/readme.md#void-release)). A repeated approval posts no such transaction either, and no approval derives again an opening balance or gap adjustment that a person voided ([rule](../ledger/readme.md#live-decision-anchor)).
- `RunHints` accepts `<= 20` keywords (`<= 64` chars), a `<= 500`-char note, and up to `25` 1-based `target_pages` for targeted 2.5x page re-extraction (`MultiCaliberWorksheet`), hashed by `run_prompt_digest` into `prompt_digest` (empty `target_pages` is omitted to preserve base digests). Every run stores both columns at creation.
- **Classify again with hints (#2994, S4b-1).** `POST /statements/{id}/runs` takes `kind` `extract` or `classify` and `hints`. The body has no `model` field: a body with `model` gives 422, and the route never reads the model catalog (#2953). The run uses the model role of the environment. A classify run needs a `PARSED` statement (else 400; 409 if the status changed under the lock). Hints are allowed for every file type, because the model classifies the rows of a CSV too: `hints_apply_to_file_type` is an extraction rule only. `start_user_classify_run` shares `_start_user_run` with `start_user_extract_run`: the statement lock first, then the run insert with the latest run as parent, no status change, no commit. The route commits, then `submit_classify_run` runs `execute_classify_run` as a tracked task of the API process. If the task cannot start, the run fails with `dispatch_failed` (503). If the process dies, the run stays `requested` and the reaper fails it with `claim_timeout` after 5 minutes: the user starts it again.
- **Prompts, context & classification flywheel (#2994, #3302).** `reconciliation` owns `transaction_classification.py`, `ClassificationRule`, `TransactionClassification`, `AiFeedback`, `CorrectionLog`, `get_few_shot_examples`, `StatementClassificationContext`, and `CLASSIFICATION_PROMPT_TEMPLATE_VERSION = "4"`, retiring `KEYWORD_MATCH`/`REGEX_MATCH` bypasses together with `statement_posting.py`. Extraction's `statement_classification_run` gathers statement context, invokes `reconciliation` lazy ports for up to `15` latest-wins few-shot decisions and classification batches, and injects each row's `date`, `amount`, and `currency`. Extraction keeps `PARSING_PROMPT_TEMPLATE_VERSION = "5"`, including multi-account `"accounts": [...]` and `DuplicateCurrencyError` guidance.
- **Re-ask.** An automatic classify run, and a user run with no hints, ask only rows without an answer. A user classify run (trigger `rerun`) with hints asks again for each row with a model answer. It skips a row that the user decided (`corrected_by_user`, `rejected_by_user`, `accepted_by_user`), a row that the ledger covers (`ledger_covered_txn_ids`: an anchored entry, a legacy entry, an accepted transfer match) and a row whose live answer came from a run of the same statement with the same `prompt_digest`, so a run that failed resumes. A re-ask appends: the batch write inserts the new answer and sets the old one to `SUPERSEDED` with `superseded_by_id`. The key `uq_txn_classification_version` is a partial unique index on `draft` and `applied` rows (migration 0076), so history rows are allowed.
- **Extraction call and the retry loop (#3153).** `_extract_json_with_model` calls the model entry point and maps `ModelCallFailed.kind` to the `ExtractionError` kinds: `rate_limit` and `usage_limit` give `rate_limit`; `timeout` gives `timeout`; `unavailable`, `rejected` and `not_configured` give `http_error`; `bad_reply` and `unclassified` give `model_error`. A reply that `json.loads` cannot read is `json_parse`. The retry loop keeps an earlier pass when a later pass raises `ExtractionError`, `ValueError`, `ArithmeticError`, `LookupError`, `AttributeError` or `TypeError`.
- **Model failures in a classify run (#3153).** `_propose_batch` raises `ModelCallFailed` for a failed call and for a reply that is no JSON array (`bad_reply`). `execute_classify_run` catches `ModelCallFailed` for each batch and counts failed batches in `result_summary.model_failures`; when every batch fails, the run ends `failed` with `classification_failed` and skips auto-approve. Each batch makes at most 2 attempts of 60 s inside the 180 s run deadline.
- **Run id.** Each model answer records `run_id` in its tags; the run row stores hints and `prompt_digest`, and superseded answers retain their `run_id`.
- **Feedback, acceptance & superseded drafts (#3056, #2926).** `accept` persists `accepted_by_user=True` on the draft's `tags` so subsequent re-ask runs preserve user confirmation. Feedback on a draft superseded by a newer suggestion returns `409 Conflict` with `superseded_by_id` and `live_suggestion_id` without writing `AiFeedback`.
- **Preselected custody account.** When the statement states its account number, the source facts form preselects only an account of the institution whose name shows that number (`carriesAccountNumber`), and reads "xx1234" and a full number as that number. With nothing selected it always offers to create `<institution> ••<last4>`. A guess by institution name books the rows into another account. The household benchmark client selects by the same rule.
- **Run again & MultiCaliberWorksheet.** The statement review page renders `MultiCaliberWorksheet` (`caliber_observations`, `caliber_reconciliation`) with a one-click button to re-extract discrepancy pages via `hints.target_pages`, alongside `"Extract again"` and `"Classify again"` (`RunAgainPanel`).

## <a id="shared-days"></a>Days That Several Statements List

Statements of one account often list the same days: two of them list the day on which one ends and the next begins, a quarter repeats its months, and one month is exported twice. `base/shared_days.py` decides from dates, amounts and balances which rows are the same event. It does not read the wording, because two files word a row differently.

- **Two statements show one history** when each adds up, the later one opens with what the earlier one held at that moment, and both list the same amounts on every day that both cover. Two days may differ: a statement may go on, or have been saved, in the middle of its first or last day.
- An event is then on each of them once, so equal rows of one day are as many events as the statement with the most of them lists. A row that two files word alike is stored once, and is one event on both. A statement that opens with the closing balance of the earlier one goes on after it: an equal row on that day is another event.
- The books show each event once ([repeated rows](../ledger/readme.md#repeated-rows)). Every change derives this again from the approved statements, so the order of the uploads does not matter and a removed statement leaves its rows to the other one.
- Every currency that both list has to agree. A statement that disagrees shares nothing. Every approval answers `400` for it, with default categories or without. Coverage shows an `OVERLAP` or `DUPLICATE` issue for one that was approved before this rule.

## <a id="no-account-number"></a>Files Without an Account Number

An export often names its account above the table ("Account Details For:", "Account No.", "账号") or in a column of its own. `_stated_account_last4` reads that number, and the file is then bound like a PDF that prints one. A payee's account, a balance and a date are no account number, and a file that names several accounts states none.

Other exports do not say which account of a bank they are of. With the default "create the account", `base/account_of_history.py` names it from the history of the accounts that the institution already has in the same currency and of the same kind:

- **Goes on with an account:** the statement opens with the balance that another one closes with, closes with the balance that another one opens with, or shows [one history](#shared-days) with it. A balance of 0.00 proves nothing, because every new account opens with it.
- **Another account:** both cover the same days and add up, and still show other balances and mostly other amounts. It gets a new account, `<institution> 2`. When most amounts are equal, one of the files is wrong or prints another kind of date: it stays with the account and approval answers `400`, because a second account would show the whole balance twice.
- **Not known,** for example after months that are missing: the only possible account takes it, and the [gap entry](../ledger/readme.md) shows the difference. With several possible accounts approval answers `400` `custody_account_required` and the person chooses.
- Statements that still wait for approval count as evidence, so a pile of files lands in the same accounts whatever the order of the approvals.
- One account may have files with a number and files without. A file whose number is new takes over the account of the files without one when it certainly goes on with it. A file without a number is bound to the only numbered account of the institution, unless its history says that it is of another account.

## Planner Statistics Refresh After Approval

- After committing an approval, `approve_statement_workflow` schedules non-blocking background `ANALYZE` on ledger/extraction/reconciliation tables (`timeout` guarded, skipped in `testing` / non-Postgres).

## Account Coverage Contract

- `GET /api/statements/coverage` checks adjacent approved statements per account/currency against `STATEMENT_BALANCE_TOLERANCE` (`0.001`) and `CROSS_PERIOD_GAP_PLUG_TOLERANCE` (`0.10`), surfacing `GAP`, `OVERLAP`, or `DUPLICATE` issues while exempting zero-change gaps (`|delta| <= 0.10`), daily broker snapshots, and statements that agree on the [days that both cover](#shared-days).

## Typed Issue Codes, Failure Codes, and Diagnostics

- `base/issue_codes.py` defines `StatementIssueCode` (returned on `issue_codes` of statement list/detail/review responses), `RunFailureCode` (stored lowercase on `StatementRun.error_code`), and `RunDiagnosticsSnapshot` (stored redacted under `StatementRun.result_summary["diagnostics"]`).
- `RunDiagnosticsSnapshot` records modality (`pdf_vision`, `image`, `csv`), page count, batch count, per-pass durations in ms, closing/calculated/gap amounts, 1-based suspect/missing row numbers, issue codes, and failure code without merchant text or account PII. Multi-account `"accounts": [...]` replies unnest cleanly via `_expand_nested_account_parts`.
- Statement approval and posting blockers raise typed HTTP `error_id`s: `economic_disposition_required` (`409`), `envelope_confirmation_required` (`400`), `missing_statement_currency` (`400`), `custody_account_required` (`400`), and `balance_chain_mismatch` (`400`).
- `parsing_heartbeat` enforces a wall-clock cap (`PARSING_MAX_WALL_CLOCK_SECONDS`), raising `ParseWallClockTimeoutError` (`parse_wall_clock_timeout`) instead of renewing infinitely; `statement_parsing` maps wall-clock timeouts to `RetryableStatementIngestionError` for bounded retries rather than permanent `SOURCE_REJECTED`. It publishes the instant it cancels the parse as `PARSE_DEADLINE_CV` (`_base.py`); a later pass of `_extract_with_balance_retry` gets only the time left before that instant, less a margin, and the loop keeps the earlier pass when it runs out, because the cancel would discard that pass and restart the parse (#3477).
- **Single-model escalation & caliber accuracy (`#2964`):** Extraction keeps Pass 1 (`attempt == 0`, including Pass-1 automatic verification) deterministic (`thinking=False, temperature=0.0, do_sample=False`) for VCR replay parity and escalates retries (`attempt > 0`, including Attempt-3 adaptive 2-page splitting) and explicit `target_pages` reruns on the same multimodal model (`thinking="high"` without `temperature`/`do_sample`) within `MAX_ESCALATED_PAGES_PER_STATEMENT = 6`. `_media` downgrades dense pages gradually (`2.0 -> 1.6 -> 1.25 -> 1.0`) and falls back to JPEG (`quality=85`) before sub-`1.0x` scaling. `caliber_reconciler` splices non-contiguous targeted pages in-place in page order and validates both multi-account `accounts[]` balances and brokerage position arithmetic (`qty * price ≈ market_value`, `sum(market_value) ≈ total_nav`). AI CSV column mapping wires `balance`, `reference`, and `currency`, and `RunKind.CLASSIFY` resolves exact `(normalized_description, direction)` `CorrectionLog` priors at zero LLM calls and hashes `current_descriptions` + `own_accounts` + resolved `small_model` into `prompt_digest`.
- Unbalanced or unverified multi-caliber extractions remain non-destructively at `status=PARSED` and `stage1_status=PENDING_REVIEW` (`#3302`), surfacing full `caliber_observations`, `caliber_reconciliation`, and `quarantined_transactions` drafts for Stage-1 review.
- `supports_reviewed_statement_envelope` and `confirm_reviewed_statement_envelope` accept `"transaction_currency"` gaps and scope `currency_unresolved=False` updates strictly to the statement's own linked Layer-2 rows without mutating sibling accounts.
