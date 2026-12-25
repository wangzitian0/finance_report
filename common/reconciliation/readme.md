# `reconciliation` — transaction-to-journal matching (domain package)

> Conforming backend implementation: [`apps/backend/src/reconciliation`](../../apps/backend/src/reconciliation). See also: `common/ledger/readme.md#decimal-rule`, `common/ledger/readme.md#async-tx-boundary`.

## Why & Ubiquitous Language

`reconciliation` links extracted `AtomicTransaction` facts to posted `JournalEntry` rows, scores confidence, and routes ambiguous candidates into review instead of guessing.

- **`ReconciliationMatch`**: canonical disposition head for an `AtomicTransaction` (`journal_match | transfer_leg | reviewed_unmatched`), enforced to one active non-superseded head by partial unique index.
- **`ReconciliationTransferPair` / `ReconciliationTransferPairLeg`**: pairs one `OUT` and one `IN` transfer disposition per pair; decision state survives restarts.
- **`ClassificationRule` / `TransactionClassification` / `AiFeedback` / `CorrectionLog`**: own transaction categorization (`classification_rules`, `transaction_classification`), AI suggestion feedback (`ai_feedback`), and user correction priors (`correction_logs`) in `reconciliation/orm/{classification,ai_feedback,correction}.py` and `reconciliation/extension/{transaction_classification,correction_service,correction_loop}.py`.
- **`FxConversion`**: the table `fx_conversions` (`reconciliation/orm/fx_conversion.py`). No code reads or writes it; a later release drops it.
- **Consistency checks / anomaly detection**: diagnostic checks (`duplicate`, `transfer_pair`, `anomaly`) run over matched state without altering match scoring.
- <a id="recurring-charges"></a>**Recurring charge** (`reconciliation/base/recurring.py`): outflows of one currency whose descriptions are equal once case, punctuation and all-digit words are dropped. It is recurring when the last three months before a charge start 25 to 35 days apart, the charge itself is at most 35 days after the last start, at least two of the three first charges cost the same, and at most one of the three months holds a further charge. A charge above the highest of the three is flagged `RECURRING_PRICE_INCREASE`; a charge less than 25 days after the start of its month is flagged `RECURRING_SECOND_CHARGE`. Both inform and hold nothing back: they are `low`, the severity batch approval ignores, and they reach `GET /reconciliation/transactions/{txn_id}/anomalies` and the anomaly consistency checks. A price rise is ordinary, so no statement waits for one. Not detected: a payee whose price is different every month, one that charges more or less often than monthly, and a description that changes by more than numbers.

## Cross-package edges

`extraction` (`AtomicTransaction`, statement run/approval ports), `ledger` (`JournalEntry` linked by ID only, no cross-domain FK), `portfolio`, `pricing` (FX rates), `audit`, `workflow` (read-only CQRS consumer).

## Governance

Accuracy harness (`apps/backend/tests/reconciliation/test_reconciliation_audit.py`) gates `>= 95%` accuracy, `< 0.5%` FP, `< 2%` FN, `< 10s` runtime. It walks its own scenarios with the live pruning, combination, scoring and tie-break rules (`tests/reconciliation/_reconciliation_audit_harness.py`); it does not run the live matching phases.

## <a id="category-table"></a>Transaction categories and the classification prompt (#3508)

`apps/backend/src/reconciliation/base/category_table.py` is the one table of the catalog: each `TransactionCategory`, its accounting definition, the nature of the account on the other side, and the name of the account that code books it on.

- **Derived, never restated.** `CATEGORY_ACCOUNTS`, `BALANCE_SHEET_ACCOUNTS`, `CATEGORY_NATURES` and `NON_PNL_CATEGORIES` come from the table, and the account type of each account is the type of its nature. The prompt lists each category of the policy with its definition, grouped into income, expense and neither.
- **A definition states accounting meaning.** It is never edited to change the answer for a row. An edit raises `CLASSIFICATION_PROMPT_TEMPLATE_VERSION` and needs a new recording of the baseline and of the replay test.
- **Interest paid and income tax** have their own categories. `INTEREST_EXPENSE` holds nature `interest_expense`. `INCOME_TAX` holds `operating_expense`: income taxes paid are an operating cash flow (IAS 7, ASC 230), and no nature is specific to them. Both are money out; an income-tax refund is `REFUND`. On the income statement both fall on `expenses.other`. In the cash-flow statement the nature decides the activity: income tax paid is operating, and interest paid is operating under `personal_us_gaap_like` and financing under `personal_hkfrs_like` ([reporting](../reporting/readme.md)). Categories are stored as strings (JSONB tags and `correction_logs`), so no migration adds one.
- **What the model is told of the user's accounts:** for each active asset or liability account that is not a system account (at most 20, by name): its name, or `institution *last4` when a custody binding names it, its type, its currency and its confirmed `nature`. A suggested nature is never sent. Every user or statement text is cleaned first: control and format characters become spaces, emails are masked, and it is cut at 80 characters. It is sent as a JSON value in a block that says it is data.
- **A change asks again.** The digest of a classify run holds the rendered category table and the accounts exactly as the prompt holds them (`run_prompt_digest`).
- **Policy version.** A new category does not raise the policy version: stored answers stay valid, and drafts of the current version stay open to promotion.

## Scoring, thresholds, and the state machine

### <a id="thresholds"></a>Thresholds

Defaults live in `apps/backend/src/reconciliation/base/config.py` (`DEFAULT_CONFIG`), loaded from `apps/backend/config/reconciliation.yaml` with env overrides (`RECONCILIATION_AUTO_ACCEPT_THRESHOLD`, `RECONCILIATION_REVIEW_THRESHOLD`, `ENABLE_AI_RECONCILIATION`) via `load_reconciliation_config()` in `apps/backend/src/reconciliation/extension/config.py`, and executed by `execute_matching` in `apps/backend/src/reconciliation/extension/matching.py`. Scoring weights: amount `0.40`, date `0.25`, description `0.20`, business `0.10`, history `0.05`; tolerances: `0.5%` / `$0.10` / `±7 days`. `extension/candidate_policy.py` owns candidate pruning, grouping, and rule scoring; `extension/entry_reads.py` owns the ledger candidate reads; `base/config.py` stays pure.

- **Only the same amount is accepted by itself (`matching.py`)**: a candidate whose bank-side amount differs from the row (or from the row group) by any amount records the difference as `amount_gap` and scores at most `auto_accept - 1`, after the model's judgment too, so it waits in the review queue. There a person can accept it only within the accept-time tolerance (the larger of 1% of the row and 0.10) and can otherwise only reject it.
- **Semantic scoring without rule cap (`matching.py`)**: when `enable_ai_reconciliation` is active and hard amount conservation holds (`scores["amount"] >= 80.0`) below `auto_accept`, AI semantic judgment (`ai_semantic_score`, `0..100`) sets `match_score` directly without the legacy `0.7*rule + 0.3*AI` ceiling; failed model calls leave the algorithmic score intact and mark `ai_semantic_unavailable`.
- **Unified Disposition Orchestrator (`reconciliation/extension/disposition_orchestrator.py`)**: posts approved statements via `orchestrate_statement_disposition` (`>=60` confidence only; `<60` confidence routes to Stage 2 review as `low_confidence_requires_stage2_review`, never silent Miscellaneous Expense), named Processing legs (`post_named_transfer_legs`), and pending processing transfer queries.

| Score Range | Action | Transition |
|---|---|---|
| `>= 85` | Auto-Accept | `pending -> auto_accepted` |
| `60-84` | Review Queue | `pending -> pending_review` |
| `< 60` | Stage 2 Review Required | stays `pending`, blocks auto-posting to Misc |

<a id="same-money"></a>**An entry is a row's money only when it moves the row's account, the row's way** (`entry_bank_side_amount`). The amount compared with the row is the entry's net change to the account of the row's statement, in the row's currency: a debit of that account for `IN`, a credit for `OUT`, for a bank account and for a card alike. An entry that moves the account the other way, or does not touch it, is not a candidate at all. For a row of a brokerage statement, or of a statement that has no account yet, each asset or liability account of the entry is tried: direction and amount are checked and the account is not. Scoring, candidate pruning and multi-entry combinations (each entry must move the account the row's way) use this one amount. Acceptance by a person compares the same amount; where the entry does not move the row's account (a suggestion made before the statement had one), it checks direction and amount only. **A statement is not approved while a suggestion for one of its rows that holds a hand-recorded (`manual`) entry waits for a decision** (`rows_awaiting_a_match_decision`, review reason `match_pending`): posting the row would book the money twice if the two are one. Accept or reject the suggestion, or void the entry.

<a id="entry-claims"></a>**A row holds one account side of an entry, never the whole entry** (`EntryClaims`). An entry that moves several accounts (a transfer, a [split](#reviewed-split)) is the money of one row on each of them. A side is held by a row with a live journal match to the entry (`pending_review`, `accepted` or `auto_accepted`). The row that the entry was posted from has no match record, and always keeps its side, so a row is never matched to an entry that another row of the same account posted. A row that two statements list is posted for each of them, and the books [count it once](../extraction/readme.md#shared-days): with a match in place of its own entry, the row would be lost when the other statement is removed. A held side takes no second row on that account. A row of another account can hold its own side of the entry. When a statement is rejected or removed, the matches of other rows to its entries are released with them. A match holds the whole entry when its row's account is unknown or is not one that the entry moves, and a row with no known account needs an entry that no match holds. A `reconciled` entry stays a candidate while a match holds it. Two legs of a split on the **same** account count as one side of their sum: two receipts for them are not matched one by one.

<a id="compare-before-posting"></a>**The system posts a statement row only after it looked for the row among the hand-recorded entries** (`match_rows_with_hand_entries`), whether or not anyone ran matching. Both posting paths of an approval call it: the default-category fill and the disposition orchestrator (approval and automatic approval after a parse). A category correction does not call it: it voids the row's entry and posts the row again, without looking among the hand-recorded entries. So it also posts a row whose entry the user had voided, beside an entry typed in since that no match of the row holds (one that a match holds is voided with the row's own, unless the [shared entry](#shared-entry-correction) rule refuses the correction). The default-category fill compares a row that a void released, and never fills it. It is the matching run's own comparison (the same candidates rule, phases and thresholds), limited to these rows and `manual` entries, with no model call: an auto-accepted match covers the row, a suggestion holds the approval, and a row that already has a match, a rejected one too, is not compared again. A suggestion made here waits for the person; a later matching run does not score that row again. A row is compared only with entries that move the account it will be posted to, and a row whose account is not known (a brokerage row, or a currency the statement's account does not hold yet) is not compared. An approval that creates a new account therefore finds nothing that was recorded on the user's other accounts: choose the existing account, or run matching first. While any row of the statement waits for a decision, the default-category fill posts nothing.

<a id="approval-books-a-row"></a>**A row comes into the books with the approval of its statement**, because only the approval compares the statement with the approved ones of the account. The disposition orchestrator makes that check (`validate_statement_period_unique`) in every approval, also when the default-category fill or a person has posted all rows by then. It lets a statement pass that agrees with the approved ones on the days that both cover ([rule](../extraction/readme.md#shared-days)): a statement often starts on the day the previous one ends. It answers `400` for one that does not agree, and what the fill posted is undone with it. So a matching run posts no transfer leg for a row of a statement in review; it only looks for entries that are the row. Only a person posts such a row before the approval, by deciding that one row (`reviewed-dispositions`).

<a id="matching-lock-order"></a>**The matching run's lock (`acquire_matching_run_lock`) comes before any statement transaction row lock.** A matching run takes its lock and then the rows. The default-category fill therefore takes it before it reads or locks the rows.

`score_description` owns the single normalized `SequenceMatcher` + token-overlap similarity formula (`normalize_text` includes CJK bigrams, and memos compare truncated via `fit_journal_memo`).

### <a id="state-machine"></a>State machine

- Lifecycle: `PENDING_REVIEW -> ACCEPTED / AUTO_ACCEPTED / REJECTED -> SUPERSEDED` (`superseded_by_id` + `version`).
- Rejected suggestions remain historical audit records (`claimed` only by active `PENDING_REVIEW`/`ACCEPTED`/`AUTO_ACCEPTED` rows); transactions reappear in `/reconciliation/unmatched` for manual `POST /reconciliation/unmatched/{txn_id}/reviewed-dispositions` adjudication (`ReviewedDispositionCommand`).
- <a id="void-release"></a>**A user's void releases the matches**: the journal Void (`void_entry_releasing_dispositions`) accepts a `posted` or `reconciled` entry, supersedes every live match whose `journal_entry_ids` hold it (their transactions return to unmatched), and voids a linked FX settlement. Those transactions, and the one the entry was posted from (`source_id`), are marked `released_by_void` in `score_breakdown`, on a `superseded` record when no released match holds the posted one (statement approval writes none). **The matching run never posts a marked transaction**: it may match it to another entry, and only a person's decision posts it. A repeated approval of an `APPROVED` statement posts no marked transaction, with default categories or without them. An approval that fills default categories never posts a marked transaction that nobody has decided again, from a default or from a category already on the row: it answers `409`, and the statement stays in review with `voided_transaction_needs_decision`. A refused approval books nothing, also of what it had filled, because a row of a statement that waits would count beside the same row of an approved one. Automatic approval after a parse (`auto_approve_parsed_candidate`) leaves a statement that holds a marked transaction in review, with the reason in `validation_error`. A void reversal is never a match candidate, and neither is a [settlement or the entry it took back](../ledger/readme.md#repeated-rows). The journal Void answers `409` for an entry that was taken back. The other entries of a released match keep their status: a `reconciled` sibling can be voided but not matched again (the database guard allows no `reconciled -> posted`).
- <a id="decided-before"></a>**A row that a person booked is booked so again** (`book_as_a_person_decided`). When a statement is removed or rejected, its entries are voided. When the row comes back, both posting paths first look for the last entry of the row. If a person had named its other side (`named_by`), the row is booked to the same accounts with the same amounts, also when it was split, before any suggestion or default category is used. An entry that the person voided does not come back, and a category given since then wins.
- **A guess is no evidence of a transfer**: a `TRANSFER` leg that the model gave less than `auto_apply_threshold` (85) reaches the [ledger's rule](../ledger/readme.md#transfer-settlement) as a guess. It meets its other side like any other leg, in any currency; with no other side it is income or spending. A person who accepts or corrects the row makes it sure.
- A pair of legs ends when one of them leaves the books, and the other is then free for a new pair (`persist_transfer_pairs`).
- Transfer legs (`post_named_transfer_legs`) post through `1199` Processing in effective `base_currency` only, storing the AI/user score (`100` when user-confirmed).
- `settle_transfers_of_book` runs last in every operation that posts or voids a row or changes which statements are approved. Callers go through `settle_transfers_after_change` (extraction), which then joins the statements of each account that it returns. It hands the approved statement periods, the paired legs and the categories to the [ledger's rule](../ledger/readme.md#transfer-settlement) for the other side of each transfer.

### Design constraints

- Always record `score_breakdown` on auto-matches; lock rows on manual review transitions; pre-fetch period candidates via `ReconciliationRepository` (`MatchingContext`) to avoid N+1 queries.
- `list_pending_transactions` excludes transactions already posted from their statement (`posted_statement_source_ids`), while `get_reconciliation_stats`, unscoped `/reconciliation/unmatched` and the transfer phase of a matching run leave out the rows of statements in review (`include_pending_stage1=False`, `#2826`).
- Statement reject/retire calls `release_transaction_dispositions` to mark released matches `SUPERSEDED` without deleting audit history or unpairing active pairs silently (`#2888`).

## Two-Stage Review & Balances

### Stage 1 — record-level review

- `/statements/{id}` validates intra-statement balances (`opening_delta <= 0.001` and `closing_delta <= 0.001`), surfaces cross-period `Prior Gap (3198)` diagnostics (`abs(delta) <= 0.10`), and transitions `PARSED / pending_review -> APPROVED` or `REJECTED`.

### <a id="per-currency-balance-reconciliation"></a>Per-currency balance reconciliation

Multi-currency statements store `currency_balances` (`[{currency, opening, closing}]`). `validate_balance_per_currency` checks each currency independently (`opening_ccy + IN_ccy - OUT_ccy == closing_ccy` within tolerance) and never sums across currencies.

### <a id="fx-cross-currency-transfer-pairing"></a>FX / cross-currency transfer pairing

Two transfer legs in two currencies pair when their amounts in the base currency are close and their days are near (`ledger.find_transfer_pairs`, `persist_transfer_pairs`), and the difference between them is booked as the result of the exchange. Rows that are no transfer legs never pair across currencies: equal value on one day is no evidence, as a salary in dollars may be worth the rent. A person or the model names such a row a transfer, and then it is a leg.

### Stage 2 & Reviewed Disposition

- Workbench `/reconciliation` tabs (`?tab=matches|unmatched|review-queue`) default to `unmatched` when items exist (`#2646`).
- `accept_match()` and `POST /reconciliation/matches` share `accept_pending_matches()`: lock matches once, batch-load transactions/entries/anchor links (`~2` SQL per extra match), block if unresolved checks exist in scope (`run_id` when specified), reconcile existing linked journal entries (without fabricating entries/accounts/categories), and return `{approved_count, journal_entries_reconciled}`.
- `reconciliation_match_journal_entries` is the trusted audit link table alongside compatibility `journal_entry_ids`.
- `POST /reconciliation/unmatched/{txn_id}/reviewed-dispositions` requires explicit non-transfer intent, active counter-account, and rationale, or a split (next point) with a rationale; it atomically appends `OBSERVATION` + `DECISION` `TraceRecord` rows and posts one entry under an `AtomicTransaction` lock. `UnmatchedBoard` awaits queue/account refresh before retiring the posted item, discards stale out-of-order refresh responses, and preserves inline-created counter accounts until returned by the server.
- <a id="reviewed-split"></a>**Split of one row** (`legs`, 2 to 10 of `account_id`, `intent`, `amount`, and `category` for income, expense, refund and interest): each leg passes the single-account rules (`DispositionPolicy.decide_split`), the amounts add up to the row amount exactly, and no leg is the statement's own account. It posts **one** entry: the statement account takes the whole row on one line, and each leg takes its share on the other side. The person types every share; nothing computes an amortization schedule. The decision records the intent that all legs share, else `unknown`; a principal, card-repayment or investment leg therefore carries `LOAN_PRINCIPAL`, `CARD_REPAYMENT` or `INVESTMENT_TRADE` on its line, which the cash-flow report reads.
- **Deciding a row again:** while its entry is live, the same request answers with that entry and a different one is refused. After the entry is voided, a new request, equal or different, posts a new entry and supersedes the earlier decision.
- <a id="shared-entry-correction"></a>**A category correction never voids more than its row:** it voids the entries of the row and of its match, then posts the row again with one counter account. On an approved statement it is refused with `409`, changing nothing, when one of those entries has more than two lines, was posted from another source, or is held by another row's live match (a suggestion too). Void that entry in the journal, then decide the row again. A row that another statement of the account lists too gets the same answer when the correction would change nothing, because an entry that a match holds [stands for both](../ledger/readme.md#repeated-rows). That such a row is a `TRANSFER` is accepted: the books say so already. A hand-recorded entry that only the corrected row holds is still voided, on every account that it moves.
- **Reply shapes.** `_reply_items` reads an array, one row object, an object around one array, bare row objects (an array without its brackets), or an array inside prose. Loose objects inside prose are never read. A truncated reply, and a reply that answers no row of the batch without abstaining (`[]` or nulls), is a failed call (`bad_reply`): its rows stay unclassified, and the classify run shows `failed` or `partial`.
- **Single-model classification escalation, partial batch salvage & exact priors (`#2964`):** `_align_indexed_items` salvages valid indexed items instead of dropping an entire batch on one bad or duplicated index; `build_classification_prompt` appends `reference` and `balance_after` when present; `propose_categories` escalates hard rows (`confidence < 85`, `amount >= 1000`, `TRANSFER`, `UNCLASSIFIED`, or missing proposals) in a bounded second pass (`thinking="high"` without `temperature`/`do_sample`, capped at `MAX_ESCALATED_CLASSIFY_ROWS_PER_STATEMENT = 40` per run). `correction_service` indexes CJK bigrams alongside Latin tokens (candidate scan `500`) and exposes `lookup_exact_correction_priors` so exact `(normalized_description, direction)` matches resolve deterministically in `plan_classification` with zero LLM calls. Non-P&L foreign-currency rows with no direct balance-sheet counter-account route via `Processing (1199)` in `auto_fill` instead of `General Expense`/`General Income`.

## API Endpoints & Key Files

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/statements/{id}/review` | Stage 1 review payload with PDF URL |
| `POST` | `/statements/{id}/approvals` | Stage 1 approve with balance validation |
| `POST` | `/statements/{id}/rejections` | Stage 1 reject + extract rerun |
| `GET` | `/statements/{statement_id}/conflicts` | Duplicate and transfer-pair candidates, and approved statements of other accounts that hold the same rows |
| `POST` | `/statements/{statement_id}/conflict-resolutions` | Confirm that the listed duplicate and transfer-pair candidates are different transactions; links no rows |
| `GET` | `/reconciliation/review-queue` | Stage 2 queue (`optional run_id`) |
| `POST` | `/reconciliation/consistency-checks/runs` | Run consistency checks |
| `POST` | `/reconciliation/consistency-checks/{id}/resolutions` | Resolve consistency check |
| `GET` | `/reconciliation/consistency-checks` | List/filter consistency checks |
| `GET` | `/reconciliation/transfers/summary` | In-transit processing transfer summary |
| `GET` | `/reconciliation/transfers/pending` | Pending unpaired processing transfer legs |
| `PATCH` | `/reconciliation/matches/{id}` | Accept or reject a single match (`action`) |
| `POST` | `/reconciliation/matches` | Batch accept or reject matches (`action`, optional `run_id`/`min_score`) |

## Posting Lock Order

Every multi-row or single-row statement posting and correction path acquires row locks in one global order so concurrent approvals, reviewed dispositions, and category corrections never form lock cycles:

1. `StatementSummary` (`FOR NO KEY UPDATE`, ordered by `id`)
2. `AtomicTransaction` (`FOR NO KEY UPDATE`, ordered by ascending `id`)
3. `ReconciliationMatch` / `ClassificationRule` / `TransactionClassification`
4. `Account` (`FOR KEY SHARE`, allowing concurrent postings against a shared counter account)
5. The advisory lock `transfer-settlement:<user_id>` (`settle_transfers_of_book`), held until the transaction ends

Key files: `src/reconciliation/base/classification_vocabulary.py`, `src/reconciliation/orm/{classification,ai_feedback,correction,fx_conversion,consistency_check,reconciliation}.py`, `src/reconciliation/extension/{disposition_orchestrator,matching,candidate_policy,entry_reads,consistency_checks,adjustment,transfer_pairs,transfer_settlement,anomaly,review_queue,reviewed_disposition,transaction_classification,correction_service,correction_loop}.py`, `src/routers/{reconciliation,statements}.py`, `apps/frontend/src/components/reconciliation/{Workbench,Stage2ReviewQueue,ReconciliationAdjustmentPanel}.tsx`.
