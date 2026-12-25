# Confirmation Workflow — Parse-Confirm

> **SSOT Key**: `confirmation-workflow`.

## Status Fields & Tolerance

`StatementSummary.stage1_status` (`PENDING_REVIEW`, nullable after upload) is the review of a statement.

| Context | Tolerance | Source |
|---|---|---|
| Stage 1 balance-chain validation | `0.001 USD` | `src.audit.base.promotion.STATEMENT_BALANCE_TOLERANCE` |
| Cross-period statement gap plug (`3198`) | `0.10 USD` | `src.ledger.account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE` |

## <a id="state-machine"></a>State Machine & Rules

```text
upload -> parsed -> (score >= 85 + 0.001 USD + agrees with the approved statements on shared days -> approved)
                          -> (pending_review -> approve_statement -> approved | reject_statement -> rejected -> re-parse)
```

- Always scope mutations by `user_id`. Reject + re-parse instead of in-place editing (no edit-and-approve endpoint exists).
- A first upload needs no account: when the reading is proven (`reading_proven`: its rows add up to the balances that the file prints, and no fact is in doubt), the automatic approval creates the account that the file names.
- Block Stage 1 approval on `> 0.001 USD` balance-chain error. Equal rows and opposite rows of one statement do not block it: the balances of the file count each of them.
- <a id="unsure-rows"></a>A row that nobody can name does not hold its statement back: it is in the books as To Confirm, and a person says what it was ([book](../book/readme.md)).
- Block Stage 1 approval, until the reviewer confirms one different account, when an approved statement of another account of the user holds the same rows: equal date, absolute amount and direction on at least 3 rows and 80 percent of the statement with fewer rows. A confirmation covers the statements approved before it; a statement approved later needs a new confirmation (#2917).
- Render Stage 1 rows with LOW rows on top, unrated rows marked `Not rated`, wrapped descriptions, and source preview only for PDF/PNG/JPG (`GET /api/statements/pending-review`, `POST /api/statements/{id}/{approvals,rejections}`).

### <a id="confidence-tier-rollup"></a>Confidence Tier Rollup & Promotion Gate

Confidence ranks `TRUSTED > HIGH > MEDIUM > LOW`. Aggregates take the minimum tier of contributing rated facts (excluding unrated adjustments; `null` if none rated). `src.audit.promotion` enforces `authoritative <=> invariants_pass and confidence >= tau`.

Related: [common/extraction/readme.md](./readme.md) · [common/audit/readme.md](../audit/readme.md#source-type-trust-hierarchy-provenance) · [common/meta/schema.md](../meta/schema.md)
