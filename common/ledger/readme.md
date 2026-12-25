# `ledger` — double-entry bookkeeping bounded context

> Owned spec for double-entry bookkeeping and the `1199` Processing virtual account. Conforming implementation: [`apps/backend/src/ledger/`](../../apps/backend/src/ledger/). Money value kernel (`Money`, `Currency`, `ExchangeRate`, `convert`, `to_money`): [`common/audit/money`](../audit/money/readme.md#money-type).

## 1. Source of Truth

| Concern | Location |
|---|---|
| Core bookkeeping & posting | `apps/backend/src/ledger/extension/accounting.py`, `apps/backend/src/ledger/extension/anchored_posting.py` |
| Narrow-waist posting & reconciliation splits | `BalancedPostingCommand`, `submit_balanced_posting_command`, `apps/backend/src/ledger/splits.py` |
| Processing & single-leg FX transfer settlement | `apps/backend/src/ledger/extension/processing.py` (`create_transfer_out_entry`, `create_transfer_in_entry`, `settle_fx_transfer_pair`) |
| Pure processing rules & COA vocabulary | `apps/backend/src/ledger/base/processing.py`, `apps/backend/src/ledger/base/vocabulary.py` (`general_account_name`) |
| Account nature vocabulary | `apps/backend/src/ledger/base/nature.py` (`AccountNature`, `ACCOUNT_TYPE_BY_NATURE`) |
| Account, FX & equity resolution | `apps/backend/src/ledger/extension/account_service.py` (`get_or_create_default_account`, `get_or_create_fx_gain_loss_account`) |
| ORM models | `apps/backend/src/ledger/orm/account.py`, `apps/backend/src/ledger/orm/journal.py` |
| Schemas | `apps/backend/src/schemas/journal.py`, `apps/backend/src/schemas/account.py` |

## 2. Architecture Model

<a id="accounting-equation"></a>
### Accounting Equation

```text
Assets = Liabilities + Equity + (Income - Expenses)
```

Every `posted` / `reconciled` journal set must satisfy this equation. Normal balances: Debit for `ASSET` / `EXPENSE`; Credit for `LIABILITY` / `EQUITY` / `INCOME`.

<a id="account-nature"></a>
### Account Nature

`AccountType` says which side of the equation an account is on; `AccountNature` says what it holds. Each nature belongs to exactly one type (`ACCOUNT_TYPE_BY_NATURE`). An unclassified account has no nature (`None`); there is no "unknown" member. The framework statements, the cash-flow statement and package readiness read it (`common/reporting/framework-reporting.md`, Nature Placement).

- **Two columns** (`accounts.nature`, `accounts.suggested_nature`, both nullable): `nature` is confirmed, by a person or by the code that owns the account. `suggested_nature` is a guess that waits for a person. A check constraint on each column refuses a nature of another account type.
- **Every constructor states it** (`apps/backend/tests/ledger/test_account_nature_storage.py`): each function that can create an account takes `nature` without a default, and `None` is an explicit statement. An account that a lookup finds keeps its own nature, and a child never takes the nature of its parent.
- **A guess is a suggestion**: whether a statement's own account is a bank account or a credit card is a heuristic (`is_credit_card_statement`), so the statement paths pass the nature as `guessed`. It still keeps them off an account that a person classified otherwise, and a new account takes it only as `suggested_nature`. The account stays unclassified, and the report package names it, until a person confirms it.
- **A conflicting account is not reused**: a lookup that is asked for a nature skips an account whose confirmed nature differs, and creates a separate one. `listed_security` and `fund` are compatible. An unclassified account stays usable. The account that a custody binding names always wins for its statement identity. The rounding difference account takes both operating natures, because one account serves both directions.
- **What code states:**

| Account | Nature |
|---|---|
| Processing (`1199`) | `cash_in_transit` |
| Opening Balance Equity (`3199`), Unexplained Statement Gap Equity (`3198`) | `opening_balance`, `unexplained_gap` |
| Valuation Adjustment Reserve | `valuation_reserve` |
| Realized FX Gain, Realized FX Loss | `fx_gain`, `fx_loss` |
| Brokerage Cash; Brokerage Investments and broker import accounts | `cash`; `listed_security` |
| Realized Capital Gains, Dividend Income, Dividend Withholding Tax | `investment_gain`, `dividend_income`, `withholding_tax` |
| A statement's own account (bank or card) | none: `cash` or `credit_card` is only suggested |
| Category accounts (`CATEGORY_NATURES`) | `interest_income`, `investment_gain`, else `operating_income` / `operating_expense`; `loan`, `listed_security` |
| `BankRoundingDifference` | `operating_income` or `operating_expense` |
| General fallback accounts, accounts that a person types | none |

- **A person confirms** through `POST /api/accounts` and `PUT /api/accounts/{id}` (`nature`; an explicit `null` on update clears it). A nature of another type is a `400`, and so is a nature that only the system sets (`SYSTEM_ONLY_NATURES`: `cash_in_transit`, `opening_balance`, `unexplained_gap`, `valuation_reserve`). System accounts stay immutable. The statement review states no nature for the account that it creates: card or bank is the same guess, so a person confirms it under Settings, Accounts.
- **Code suggests** (`suggest_account_nature` in `ledger/base/nature.py`, `apps/backend/tests/ledger/test_account_nature_suggestion.py`): a new account without a nature gets `suggested_nature` only where there is evidence, and a suggestion never becomes `nature`. An asset account gets `cash` from the cash rule of the cash-flow statement (`looks_like_cash_account`) or from a bank statement that is bound to it. A liability account gets `credit_card` from a bound statement only. An equity account gets `owner_equity`, the only nature that a person can give it. A code in `NON_CASH_ASSET_CODES` gets nothing. Every other account gets nothing: no suggestion is better than a weak one. Binding a statement to an existing unclassified account suggests the same way.
- **The model suggests** (`ledger/extension/nature_suggestion.py`, `apps/backend/tests/ledger/test_account_nature_model_suggestion.py`): `POST /api/accounts/nature-suggestions` runs only when a person asks. It asks about their own unclassified accounts (at most 100, those without a suggestion first; no system account, and no equity account, which has one choice). The prompt is generated from `NATURE_DEFINITIONS` and holds each account's type, currency, cleaned name (long digit runs removed) and statement institution. An answer is kept only when it is a definition of the account's own type, and only in `suggested_nature`; it replaces what code guessed, and no answer keeps the guess. A user with AI classification off gets a `409` and nothing is sent.
- **The screens** (`apps/frontend/src/lib/accountNature.ts`, `tests/tooling/test_openapi_and_api_contracts.py`): the account form and the Accounts tab offer a person the natures of the account type, without the system-only ones, in plain words. The suggestion is pre-selected; only a save or a confirm click writes `nature`.
- **Existing rows** (migration `0086_account_nature`): confirmed only for system accounts, the codes `AUTO-BANK`, `AUTO-CARD` and `AUTO-ASSET`, a typed code together with automation's own name (`2210`, `1310`, `1210`, `1120`, `4210`, `4310`, `5240`, `4320`, `5310`), an account without a code whose exact name and type are automation's own (the category accounts, `BankRoundingDifference`, the Valuation Adjustment Reserve), and asset accounts of bank custody bindings. A bound liability without `AUTO-CARD` can be a loan, so it only gets `suggested_nature = credit_card`. Migration `0088_statement_nature_guess` then moves back to the suggestion what a statement heuristic chose between the two: `cash` on `AUTO-BANK`, `credit_card` on `AUTO-CARD`, `cash` on a bound account without a code that an early confirmation created (`Created from confirmed statement import …`, always an asset), and either value on a code-less account that carries the name the confirm screen offers (`<institution> account`). A code-less account with any other name stays confirmed, because nothing on the row tells whether the screen or a person made it. No other name confirms anything; the cash keyword rule of the cash-flow statement only fills `suggested_nature`.

### Multi-Currency Journal Balance & Immutability

- Journal balance is evaluated in effective `base_currency` (`SGD` by default). Non-base lines require positive `fx_rate` (`base_amount = line.amount * line.fx_rate`), and base debits must equal base credits within `0.01`.
- Nominal balance helper: `calculate_account_balances`; base-converted helper: `calculate_account_balances_in_base_currency`.
- Database triggers and constraints reject posted/reconciled entries with `< 2` lines, unbalanced base totals, or missing FX rates, and forbid direct updates/deletes on posted/reconciled facts.
- Correction uses append-only void/reversal preserving the original entry's historical base currency (`journal_entries.base_currency`), line order (`journal_lines.line_no`), and scale (2dp amounts, 6dp FX rates).
- `JOURNAL_MEMO_MAX_LENGTH` (`500`) is enforced at input schemas and truncated cleanly by `fit_journal_memo` before anchor hashing.
- All financial writes enter through `submit_balanced_posting_command` (`BalancedPostingCommand`) or `submit_anchored_journal_entry` (and batch port `submit_anchored_journal_entries`), which enforce base-currency balance (`<= 0.01`), tenant ownership, and audit `TraceRecord` authority (`anchored|legacy_unproven`, joined via `current_anchored_journal_entries`). Sequential same-currency and foreign-currency transfers post single-leg arrivals onto the single per-user `1199 Processing` account in `base_currency` (`create_transfer_out_entry`/`create_transfer_in_entry`), pair within `±2 days` on base-equivalent amounts (`find_transfer_pairs`), and settle base-currency FX variance (`settle_fx_transfer_pair`) to `4320 Realized FX Gain` / `5310 Realized FX Loss`. `ledger` contains zero English transfer-keyword heuristics.
- Journal lines enforce strict tenant ownership (`Account.user_id == JournalEntry.user_id == user_id`).
<a id="account-identity"></a>
- **Account identity** (`apps/backend/tests/ledger/test_account_identity.py`): automation never posts onto an account that belongs to another purpose.
  - The Realized FX Gain account is found by name, not by code. `4210` belongs to dividend income; a row named `Realized FX Gain` that still carries `4210` keeps receiving FX gains and never a dividend.
  - The investment side (broker import) reuses only accounts with a `NON_CASH_ASSET_CODES` code. The cash side (statement custody) never reuses one. Both may carry the same name.
  - A position that already sits on a cash account of the broker's name is updated there, so a holding is never counted twice.
- Account `parent_id` enforces tenant ownership (`get_account(db, user_id, parent_id)`) on create/update and rejects self-parenting (`parent_id == account_id`).

### First-Use Setup

- Account create/edit share `AccountFormModal`. Guided opening balances start with a blank as-of date, accept the day before report start or a direct date before period start, and post Decimal strings through `POST /api/accounts/opening-balances`.

## 3. Design Constraints (Dos & Don'ts)

> Cross-references to this section must cite `common/ledger/readme.md#<anchor>`.

### Recommended Patterns

- Balanced `>= 2`-line entries checked in `base_currency` within `0.01`.
- Posted facts are voided, never mutated; every `JournalLine.account_id` belongs to `JournalEntry.user_id`.
- `ResolvedJournalContribution` publishes audit `TraceDecisionRef` (`decision_id`, exact target, exact assertion).

### Prohibited Patterns

<a id="decimal-rule"></a>
- **Monetary `Decimal` rule**: NEVER use `float` for monetary amounts or FX math. All API models, domain math (`src.audit.money.to_money()`), and DB columns (`DECIMAL(18,2)`) use `Decimal` with `ROUND_HALF_EVEN` (out of scope: `ExchangeRate`, 6dp security prices/quantities, ratios). Enforced by `apps/backend/tests/audit/money/test_money.py` and `apps/backend/tests/schemas/test_schemas.py`.

<a id="entry-balance"></a>
- **Entry balance invariant**: NEVER post unbalanced debit/credit entries (`debits = credits`), skip balance checks on posting, aggregate across tenants, or mutate posted/reconciled facts directly.

<a id="live-decision-anchor"></a>
- **One live entry per decision**: a decision authorizes at most one journal entry that is not `void` (partial unique index `uq_journal_entries_live_decision_anchor`). A void entry keeps its decision, so the same manual entry, the same category, or the same derived opening balance can be posted again. A manual note is fixed while a live entry holds the payload; after that entry is voided or deleted, a new note supersedes it. A person can enter a voided fact again. Approval does not derive it: an opening balance or gap adjustment that a person voided stays removed (the account then reports a missing opening balance until `POST /accounts/opening-balances` sets one; for an opening balance, the latest record of the same date and amount decides). A repeated or automatic approval posts no row whose entry a person voided, but a person who approves a statement in review posts its rows, except when the approval fills default categories ([void release](../reconciliation/readme.md#void-release)). The statement chain's own replacements (the three `*_VOID_REASON` constants) can be derived again.

<a id="async-tx-boundary"></a>
- **Async transaction boundary**: NEVER call `db.commit()` inside service methods taking a router `db: AsyncSession`. Services call `flush()`; routers own `commit()`. Documented exceptions: background workers creating their own session via `session_maker()`, and streaming generators finalizing writes after router return (`tests/ai/test_commit_boundary.py`).

## 4. Standard Operating Procedures (Playbooks)

1. Validate balance (`<= 0.01` in base currency) and tenant ownership before writing `JournalEntry` + `JournalLine`.
2. Require active non-system accounts on manual posts and explicit valid `fx_rate` for foreign-currency lines.
3. Void `posted` or `reconciled` entries by creating an opposing reversal entry in the original historical base currency and transitioning the original status to `void`. A user's void (`POST /journal-entries/{entry_id}/voidings`) enters through `reconciliation` (`void_entry_releasing_dispositions`), which releases the matches that use the entry ([rule](../reconciliation/readme.md#void-release)). A reversal entry cannot be voided: balances already leave it out, so voiding it would change nothing; the fact is entered again instead. The API marks such an entry with `is_reversal`.

## Processing Virtual Account (`1199`)

- **Role**: System-managed `ASSET` account (`code = "1199"`, `is_system = True`), hidden from normal user account lists and manual entries; reserved for in-transit inter-account transfer legs (`Entry.transfer`) created by reconciliation/classification.
- **Acquisition**: `_get_or_create_system_equity_account` handles `3199` / `3198` equity accounts; `account_service.find_or_create_account` creates Processing in a short transaction under `account-creation:<user_id>` so concurrent uploads do not collide. Reads (`find_processing_account`) never auto-create it.
- **Pairing needs the money to agree** (`_calculate_pair_confidence`): legs pair by themselves only when both bank accounts in one currency moved the same amount, or, across currencies, the base equivalents differ by at most `FX_BASE_SPREAD_TOLERANCE` (3%). Settlement books what a pair leaves as exchange gain or loss, so any other difference stays unpaired and in transit.
- **Unpaired balance**: Non-zero Processing balance flags unpaired in-transit transfers as a report readiness blocker; pairing both `OUT` and `IN` legs returns Processing balance to zero.
- <a id="transfer-settlement"></a>**Where the other side is, comes from the whole book** (`settle_transfers`, a pure rule in `base/transfer_settlement.py`). One row cannot show whether its money went to an own account; the rows of the other accounts and the days that their statements cover can. The rule looks at transfer legs, at rows that nobody could name (`OTHER_INCOME`, `OTHER_EXPENSE`, and all that is in the General accounts), and at rows whose entry already names another own account. Two rows meet when the same amount leaves one account and reaches another, at most 7 days later or 3 days earlier: a card shows a payment before the bank does.

  | What the book shows | What is added beside the row's entry |
  |---|---|
  | A row meets a row of another own account | The other side of the entry moves to Processing, unless it is there already. So each account changes only on the days, and by the amounts, that its own statements show, and Processing holds the money in between |
  | A leg meets nothing, and the model was not sure that it is a transfer | General income or expense, until its other side shows |
  | A leg meets nothing, and the first balance that another account shows after those days belongs to them: its statement starts within the window, or on the day after, or the account has a gap there | `3199` Opening Balance Equity: that balance already holds the money |
  | A leg meets nothing, and another account's last statement ends before those days are over | Nothing: the row may still come |
  | A leg meets nothing, and none of these applies | General income or expense: the money left the books, or came from outside |

  The window of a leg that sent money is its day and the 7 days after it, and of one that received money the 7 days before it and its day. An account whose first statement starts long after the window says nothing about it. A leg leaves transit only by meeting its other side when a person chose its category, when it paid a loan or an investment, or while its own statement is not approved. Two legs in different currencies whose values in the base currency differ by at most 3% wait for exchange-rate pairing, and so do all other rows in a foreign currency. A row that a person placed on an account keeps that place (its entry's lines carry `named_by`): it takes part only when that account is another own account. What Auto-Fill takes is a default and not such a choice, also when the row is posted again.
- <a id="repeated-rows"></a>**A row that several statements of its account list is booked once** (`RepeatedRows`). Extraction says which rows are the same event ([rule](../extraction/readme.md#shared-days)). Each keeps its own entry as posted, and a settlement (`repeated_statement_row`) takes back every line of all but one, on the day of the row. An entry that is also a row of another account stays before any other, such as a payment that was matched with its receipt on the bill of a card: without it, the books lose that row too. Otherwise the entry that stays is the one that says most: the last one that a person named, then one that is paired with its other side, then one that the model was sure of. When a person calls the row a transfer, that word counts for the entry that has the other side already. None stays for an event that a person matched with an entry of their own, or whose entry a person voided while the statement of that row is in the books. Such a void holds for every row that the entry stood for, also for the receipt on the bill of a card, and so for the copies of that receipt on other bills. A void of an entry that a person typed in is no void of the event: the entry of the other statement's row counts again. An entry that was typed in for two rows of one statement stands for both.
  - Voiding the settlement says that the row is an event of its own. That holds for the row, whatever entry it gets later, and a void of that entry leaves the other rows as they are.
  - An entry that was taken back cannot be voided (`409`): the void would change nothing now, and lose the row when the other statement goes. A transfer that was matched with it waits for its other side again, and the difference of an exchange (`fx_transfer_settlement`) is booked only while both of its sides stand. After the statement with the matched side is removed, the next posting of a transfer pairs the exchange again.
  - Neither a settlement nor an entry that was taken back is offered as the match of a statement row (`is_money_of_a_row_filter`).
- **Rows of equal amount may meet by chance.** Balances stay right, because each row still moves its own account by its own amount. Income or spending changes: by one amount each when nobody could name either row, and by one amount when a row meets a leg. Naming the row, or voiding the settlement, puts it back.
- **Settlements are derived, never decided** (`settle_open_transfers`). They are `SYSTEM` entries (`transfer_settlement`, `debt_transfer_settlement` for the row of a card or a loan, `transfer_in_opening_balance`, `repeated_statement_row`) beside the row's entry, which stays as posted. Each approval, rejection, removal, correction, void, matching run, accepted match and pair decision derives them again, voids those that no longer follow and posts the missing ones. The books therefore do not depend on the order of the uploads, and a removed statement leaves nothing to repair. The statements of an account on which a settlement moved money, or on which a person voided one, are joined again, so no gap entry counts that money. A person can void a settlement. A leg then stays in transit until its other side shows, and two rows that the person parted stay apart.

## Account starting stock

- `list_opening_positions` publishes immutable `OpeningPosition` records (`opening_position_records`) with effective date, signed normal-side amount, currency, historical FX, optional journal ID, and current trace decision.
- `initialize_opening_positions(..., allow_supersede=True)` anchors each account's earliest approved statement $S_0$ against `3199 Opening Balance Equity` (`OPENING_BALANCE_EQUITY_CODE`), superseding prior openings when an earlier statement arrives or $S_0$ retires. A user has one `3199` account per currency, so the first statement may be in any of them.
- Approved statements that [agree on the days that both cover](../extraction/readme.md#shared-days) have no gap between them; the chain goes on from the one that shows the account later. Other adjacent approved statement gaps exceeding `CROSS_PERIOD_GAP_PLUG_TOLERANCE` (`0.10`) post `cross_period_gap_plug` entries against `3198 Unexplained Statement Gap Equity` (`UNEXPLAINED_GAP_EQUITY_CODE`), recalculating automatically when missing intermediate statements are approved or retired.
- Foreign-currency openings and gap plugs require historical FX rates; zero positions record trace evidence without a zero-value journal entry.
