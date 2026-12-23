# Confirmation Workflow — Match-Confirm (Stage 2)

> Match-confirm (Stage 2) half of `confirmation-workflow`. Parse-confirm (Stage 1), tolerances (`0.001 USD` Stage 1 / `85`/`60` Stage 2), and state transitions are canonical in [`common/extraction/confirmation-workflow.md`](../extraction/confirmation-workflow.md#state-machine). Threshold details: [`common/reconciliation/readme.md#thresholds`](./readme.md#thresholds).

## <a id="state-machine"></a>Cross-Cutting State Machine

See [`common/extraction/confirmation-workflow.md`](../extraction/confirmation-workflow.md#state-machine), [Status Fields & Tolerance](../extraction/confirmation-workflow.md#status-fields-tolerance), and [Confidence Tier Rollup](../extraction/confirmation-workflow.md#confidence-tier-rollup).

### Stage 2 Transitions

| From | Event | To | Guard |
|---|---|---|---|
| `pending_review` | `accept_match()` / `POST /api/reconciliation/matches` | `accepted` | No unresolved consistency checks in active Stage 2 scope; referenced entries reconcile idempotently |
| `pending_review` | `reject_match()` | `rejected` | — |
| `auto_accepted` | system auto-accept | `accepted` | Score `>= 85` |
| `accepted` | journal reconciled | `accepted` | Linked posted journal entry transitions to `reconciled` |
| `pending_review` / `accepted` / `auto_accepted` | the user voids the entry that was posted from this transaction, or one entry of a split match | `rejected` | [`common/reconciliation/readme.md#void-release`](./readme.md#void-release) |
| no match | the user voids the entry that was posted from this transaction | `rejected` (new record) | [`common/reconciliation/readme.md#void-release`](./readme.md#void-release) |
| `pending_review` / `accepted` / `auto_accepted` | the user voids any other linked journal entry | `superseded` | [`common/reconciliation/readme.md#void-release`](./readme.md#void-release) |

`accept_match()` and `POST /api/reconciliation/matches` never invent missing journal entries, categories, or accounts; they transition `pending_review -> accepted` and reconcile pre-existing referenced journal entries idempotently (`ReconciliationMatchBatchResponse` returns `approved_count`, `rejected_count`, and `journal_entries_reconciled`). See [Tolerance Reference](../extraction/confirmation-workflow.md#status-fields-tolerance) and [Confidence Tiers](../extraction/confirmation-workflow.md#confidence-tier-rollup).

## 6. API Contract — Stage 2 Endpoints (`routers/reconciliation.py`)

| Endpoint | Input | Side Effect |
|---|---|---|
| `PATCH /api/reconciliation/matches/{id}` | `match_id`, `action` (`accept` \| `reject`), optional `reason`, bearer token | `status -> accepted` (reconciles linked journal entry) or `status -> rejected` |
| `POST /api/reconciliation/matches` | `action`, `match_ids`, optional `run_id`/`min_score`, bearer token | Batch-accepts or rejects matches in scope, reconciles linked journal entries, returns `approved_count`, `rejected_count`, and `journal_entries_reconciled` |
| `GET /api/reconciliation/review-queue` | optional `run_id`, bearer token | Returns pending matches and unresolved consistency checks in scope |
| `GET /api/reconciliation/pending` | bearer token | Returns `pending_review` matches |

Stage 1 endpoints are documented in [`common/extraction/readme.md`](../extraction/readme.md#api-endpoints) (`routers/statements.py`).

## 7. Verification (The Proof) — Stage 2

| Test | File | Verifies |
|---|---|---|
| `test_stage2_queue_checks_and_resolution` | `reconciliation/test_stage2_review_router.py` | Stage 2 queue checks, filters, and consistency check resolution |
| `test_queue_and_run_id_scoping` | `reconciliation/test_stage2_review_router.py` | Pending checks queue completeness and `run_id`-scoped Stage 2 review isolation |
| `test_batch_accept_reject_idempotency_errors_and_evidence_graph` | `reconciliation/test_stage2_review_router.py` | Batch match accept/reject reconciliation, idempotent repeat handling, and unresolved-check 400 guard |

Stage 1 state-machine spec: [`common/extraction/confirmation-workflow.md`](../extraction/confirmation-workflow.md#state-machine).
