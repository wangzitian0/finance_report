# Confirmation Workflow — Parse-Confirm (Stage 1)

> **SSOT Key**: `confirmation-workflow` (parse-confirm half) | Stage 2 half: [common/reconciliation/confirmation-workflow.md](../reconciliation/confirmation-workflow.md#state-machine).

## Status Fields & Tolerance

`StatementSummary.stage1_status` (`PENDING_REVIEW`, nullable after upload) is Stage 1 statement review; `ReconciliationMatch.status` (`PENDING_REVIEW`) is Stage 2 match review. They are independent state machines.

| Context | Tolerance | Source |
|---|---|---|
| Stage 1 balance-chain validation | `0.001 USD` | `src.audit.base.promotion.STATEMENT_BALANCE_TOLERANCE` |
| Cross-period statement gap plug (`3198`) | `0.10 USD` | `src.ledger.account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE` |
| Stage 2 auto-accept / review | `85 / 60` | `src.audit.base.promotion.RECONCILIATION_{AUTO_ACCEPT,REVIEW}_SCORE` |

## <a id="state-machine"></a>State Machine & Rules

```text
Stage 1: upload -> parsed -> (score >= 85 + 0.001 USD + agrees with the approved statements on shared days -> approved)
                          -> (pending_review -> approve_statement -> approved | reject_statement -> rejected -> re-parse)
Stage 2: reconciliation_match -> (>= 85 auto_accepted | 60..84 pending_review -> accepted/rejected | < 60 unmatched)
```

- Always scope mutations by `user_id`. Reject + re-parse instead of in-place editing (no edit-and-approve endpoint exists).
- A first upload needs no account: when the reading is proven (`reading_proven`: its rows add up to the balances that the file prints, and no fact is in doubt), the automatic approval creates the account that the file names.
- Block Stage 1 approval on `> 0.001 USD` balance-chain error. Equal rows and opposite rows of one statement do not block it: the balances of the file count each of them.
- <a id="unsure-rows"></a>A row that nobody is sure of does not hold its statement back. It is booked as general income or expense and its counter line carries the tag `to_confirm`. The statement page shows such rows first, and the report package lists them as the blocker `transactions_to_confirm`, the largest first. A correction by a person posts the entry again without the tag. A user who turned off `auto_accept_ai_suggestions` decides such rows before the approval, which answers 409 until then.
- Block Stage 1 approval, until the reviewer confirms one different account, when an approved statement of another account of the user holds the same rows: equal date, absolute amount and direction on at least 3 rows and 80 percent of the statement with fewer rows. A confirmation covers the statements approved before it; a statement approved later needs a new confirmation (#2917).
- Render Stage 1 rows with LOW rows on top, unrated rows marked `Not rated`, wrapped descriptions, and source preview only for PDF/PNG/JPG (`GET /api/statements/pending-review`, `POST /api/statements/{id}/{approvals,rejections}`).

### <a id="confidence-tier-rollup"></a>Confidence Tier Rollup & Promotion Gate

Confidence ranks `TRUSTED > HIGH > MEDIUM > LOW`. Aggregates take the minimum tier of contributing rated facts (excluding unrated adjustments; `null` if none rated). `src.audit.promotion` enforces `authoritative <=> invariants_pass and confidence >= tau`; `reconciliation/extension/correction_loop.py` feeds user overrides into `CorrectionLog`.

Related: [common/extraction/readme.md](./readme.md) · [common/reconciliation/readme.md#thresholds](../reconciliation/readme.md#thresholds) · [common/audit/readme.md](../audit/readme.md#source-type-trust-hierarchy-provenance) · [common/meta/schema.md](../meta/schema.md)
