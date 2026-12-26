# `reporting` — financial report generation over the ledger (domain package)

> Conforming backend implementation: `apps/backend/src/reporting/`. FX lookup/conversion and manual valuation lines import `pricing` (`common/pricing/readme.md`). See also: `common/ledger/readme.md#decimal-rule`, `common/ledger/readme.md#entry-balance`, `common/reconciliation/readme.md#thresholds`.

## Why

Balance sheet, income statement, cash flow, and net worth read posted/reconciled ledger facts, `pricing` FX/valuations, and `portfolio` holdings through unified read-only views without mutating ledger state.

## Status

`status="active"`, `tier="CODE-ONLY"`. Core modules: `base/{types,l1_registry,report_package_contract,statement_articulation_verifier}.py` and `extension/{_core,balance_sheet,income_statement,cash_flow,net_worth,lineage,framework_report,package_document,report_traceability,report_package,reporting_snapshot,reporting_calc}.py` (portfolio market valuation basis moved to `src.portfolio`; three-statement hard articulation verifier `verify_three_statement_articulation` lives in `base/statement_articulation_verifier.py`).

## SSOT: report calculation rules

### Report snapshot determinism

- `report_snapshots` persists frozen report payloads (`is_latest` unique per point-in-time or range key, `start_date <= as_of_date`).
- `PersonalReportPackageDocument` uses `report_type = package`, freezing period, framework, readiness, source-trust summary, traceability appendix, section payloads, and extraction's `StatementDispositionPolicySnapshot`.
- `POST /api/reports/package/snapshots` persists a snapshot (`trusted` when readiness is `ready`; otherwise `draft`). The stored document keeps the open points of its day. `GET /api/reports/package/snapshots` and `GET /api/reports/package/snapshots/{snapshot_id}` reopen frozen payloads without recalculation.
- Exports (`GET /api/reports/exports` and `GET /api/reports/package/snapshots/{snapshot_id}/exports?format=json|csv`) declare headers through `ExportStreamEnvelope` (`apps/backend/src/schemas/streaming.py`).

### Report types

- **Balance Sheet** (`GET /api/reports/balance-sheet`): point-in-time equation `Total Assets = Total Liabilities + Total Equity + Net Income + Unrealized FX Gain/Loss + Net Worth Adjustment Gain/Loss`.
- **Lines of the balance sheet:** every account of a person or of a statement has a line, also at `0.00`. An account that the program made (a system account, a securities account, `Own Accounts Outside These Books`) has no line while it holds `0.00`.
- **Opening balances**: `POST /api/accounts/opening-balances` creates one balanced posted entry in base currency against `3199 Opening Balance Equity`; all reports read it through the normal ledger query (`common/ledger/readme.md`).
- **Cash flow** (`GET /api/reports/cash-flow`, `GET /api/reports/cash-flow/line-events`): journal-entry event projection. Bridge invariant: `classified + unclassified_cash + fx + opening_stock_adjustment = ending_cash - beginning_cash`. Missing FX fails closed. The activity follows the reporting standard of the user.
- **Which accounts are cash** (cash flow, its drill-down and export, the package): one set serves the cash-flow statement and the balance-sheet cash check. It is the approved custody selection (`PackageCashInputs`, `resolve_cash_flow_custody_ids`; bank asset accounts with `code != "1300"` and brokerage asset accounts with cash balances or movements) **and** every asset account with a cash nature (`cash`, `cash_in_transit`), whether or not it has a statement. Any other nature adds nothing. A name or code that reads as cash (`looks_like_cash_account`) already makes the program suggest `cash`, so such an account counts with or without statements. An asset account **without** any nature follows that rule only where the caller has no custody set at all (`None`: the cash-flow statement of a user without any statement). An empty custody set (every package without a bound cash account, or statements that bind none) never takes an account without a nature for cash by its name. While it is open what an account holds, the statement lists it in `unconfirmed_cash_accounts` and stays `unproven` (`cash_identity_compatibility_fallback` without a custody set, `cash_identity_missing` with an empty one). `1199` Processing joins when any account is cash. With an empty custody set, no cash account and nothing to name, the statement is `proven` at `0.00` when no unbacked asset cash lines exist.
- **Cash-flow activity** is stated by each counterpart (non-cash) line, never guessed from names. A system event whose producer names it (`investment_buy`, `investment_sell`, and `debt_transfer_settlement` for the row of a card or a loan: Financing) keeps one activity for the whole entry. Otherwise the first rule that applies decides:

  | Counterpart line | Activity |
  |---|---|
  | Equity line that restates a balance: system-managed account (opening balance, unexplained gap), `opening_balance` lines, entries a system producer posted, the valuation reserve | Unclassified |
  | **Stated by a person** (entry typed or confirmed: `source_type` `manual` or `user_confirmed`) on an asset or liability line: the line's category, as in the two rows below | What it states, whatever the nature of the account |
  | Account with a nature (confirmed, else suggested) | `NATURE_PLACEMENTS[(nature, standard)]` (`framework-reporting.md`); a nature without an activity is Unclassified |
  | Equity account a person holds, without a nature | Financing: owner capital is the only nature a person can give it |
  | Asset account without a nature | Investing for category `INVESTMENT_TRADE`; Operating for category `SETTLEMENT` |
  | Liability account without a nature | Financing for category `LOAN_PRINCIPAL`/`CARD_REPAYMENT`; Operating for category `SETTLEMENT` |
  | Income or expense account without a nature, with a category | The activity of the nature that the category table gives the line's category |
  | Income or expense account without a nature or a placing category, in an entry that sells an asset: cash comes in and an asset counterpart line is credited | The activity of the sold asset lines, Unclassified included (IAS 7.16: disposal proceeds are not operating). Unclassified when the sold assets have different activities |
  | Any other income or expense account without a nature | Operating |
  | Liability account against `transfer_in`/`transfer_out`/`transfer_settlement` cash | Financing |
  | `transfer_in_opening_balance` cash | None: it corrects the opening stock |
  | Anything else | Unclassified, and the report is `unproven` |

  An entry whose lines state different activities is split across them only when all its lines are in one currency and add up to the cash that moved; otherwise all of its cash stays unclassified. A typed entry states its category in the line tag `economic_category`, which the journal form offers on asset and liability lines; it wins over the nature of the account. `event_lineage` holds one record per activity of an entry.
- **Reporting standard:** one user setting, `personal_us_gaap_like` (default) or `personal_hkfrs_like`, stored in `users.reporting_standard` and served by `GET`/`PUT /api/users/me/settings/reporting-standard`. The package (preview, snapshot, readiness), the cash-flow statement, its drill-down and export read it through `get_effective_reporting_standard`. An explicit `framework_id` of the package or export API wins, and a frozen snapshot records the standard it used.
- **Net worth time-series** (`GET /api/reports/net-worth/timeseries`): capped at 366 daily/monthly points computed from pre-period balances + daily movements + spot FX (`get_exchange_rate_series`) + manual/portfolio valuations, matching `generate_balance_sheet` on each point date. Points with omitted non-zero foreign-currency balances mark `incomplete=True` and `missing_fx_currencies`, and `fx_warnings` lists `missing_fx_rate_partial_skip` entries for returned points.
- **Net worth allocation** (`GET /api/reports/net-worth/allocation`): signed base-currency breakdown by `asset_class x liquidity_class x source_currency`, reconciling to `net_worth` with drill-through `source_lines`. The class of an asset account follows its nature (`ALLOCATION_CLASS_BY_NATURE`). An account without a nature is `cash` when a statement of it exists or its name or code reads as cash, `public_equity` when its code marks securities, and else `other`.
- **Investment performance schedule** (`GET /api/portfolio/performance/report-schedule`): query params `period_start`, `period_end`, `as_of_date`, `currency`. Returns Decimal-safe schedule fields: `period_start`, `period_end`, `as_of_date`, `currency`, `xirr`, `time_weighted_return`, `money_weighted_return`, `realized_pnl`, `unrealized_pnl`, `dividend_income`, `dividend_yield`, `holdings`, `allocation`, `data_freshness`, `stale_holdings`, `source_links`, `notes`.
- **Annualized income**: included inside `PersonalReportPackageDocument` over trailing 365 days using trailing average FX rates (`standalone /api/income/annualized` removed in `#3010`).
- **Account lineage** (`GET /api/reports/account-lineage`): tenant-scoped contributing posted/reconciled journal lines for `account_id`. A line of the books also names its `source`: the row and the file. The drawer of a report number shows it (`UC-48`).
- **Report line provenance**: `imported | manual | derived | null` plus `allocation_source_type`.

### Personal financial-report package contract

- `GET /api/reports/package` returns bounded `PersonalReportPackagePreview` (keeping every section plus paginated details via `GET /api/reports/cash-flow/line-events` and `GET /api/reports/package/line-details`).
- The assembler writes document `schema_version` `3`; a frozen version `2` snapshot stays readable and exportable (`framework-reporting.md`).
- Required sections: `balance_sheet`, `income_statement`, `cash_flow`, `investment_performance`, `annualized_income_long_term`, `notes`, `traceability_appendix`.
- Required notes: `basis-of-preparation`, `reporting-period-and-currency`, `valuation-basis`, `investment-market-data`, `source-confidence-review`, `restricted-asset-treatment`, plus explicit non-compliance disclosure.
- An account or a holding that nobody can classify never fails a report. The list of open points names only the accounts with neither a confirmed nor a suggested nature, whose missing nature changes where an amount lands: asset and liability accounts with posted lines on or before the as-of date, and income or expense accounts with a line in the period that has no category of the category table (`reconciliation`). Equity accounts are never named, because owner capital is the only nature a person can give them. Until the nature is known, amounts stay on the line that the account type or the category gives (equity: `equity.owner_equity`). It also names every position whose newest statement snapshot states no asset type. A later statement that states the type clears it. A holding that only a trade records is never named, because nothing in the app can state its type. An untyped holding on the sheet stays on the securities line of the standard, and the package note `holding-asset-type-unknown` names it.
- Package readiness is produced solely by `PackageAssembler.assemble`. It is `blocked` only for figures that contradict each other or a section of another period or currency. What is missing or unsure is in `readiness.open_points`, the list of the book ([`common/book/readme.md`](../book/readme.md)) as of the date of the package: the accounts and holdings named above are points of that list and never block.
- Data quality (`GET /api/reports/data-quality`) grades adjacent statement gaps: zero-change (`|delta| <= 0.10`), tiny (`< 0.1%`, absorbed in `3198`), or material (`>= 0.1%`). It grades only; what a person can do is in the list of the book. An empty ledger (`0` statements, `0` entries, `0` transactions) returns `C_ATTENTION_NEEDED` instead of `A_AUDIT_READY`.
- Cash flow (`CashFlowAndPackagePanels`) shows an amber `"⚠ A month is missing"` with the months of `cash_bridge.opening_gap_months` and a link to `/upload` instead of `"✓ Reconciles"`.

### Multi-currency consolidation

- Reports convert foreign amounts to the requested `currency` using **period-end spot FX** (balance sheet) or **average FX** (income statement), surfacing fallback/missing-rate items in `fx_warnings` rather than silently assuming `1:1`.
- Balance sheet combines posted ledger lines, active portfolio market-value adjustments (`market_value - cost_basis`; a position without a recorded purchase has a ledger cost of zero, so its adjustment is the full market value, #2920), and manual valuation snapshots.

```python
from src.audit.money import ExchangeRate, Money, convert, to_money


def consolidate_amount(amount: Decimal, currency: str, target: str, as_of: date) -> Decimal:
    if currency == target:
        return to_money(amount)
    rate = get_fx_rate(currency, target, as_of)
    return convert(Money(amount, currency), ExchangeRate(currency, target, rate)).amount
```

<a id="net-worth-scope"></a>
- **Net worth scope (`include_restricted`)**: defaults to `DEFAULT_INCLUDE_RESTRICTED = True` (`DEFAULT_INCLUDE_RESTRICTED = true` in `hooks/useReportFilters.ts`); `PACKAGE_INCLUDE_RESTRICTED = False` in the package view. `include_restricted=false` delegates to `pricing.split_net_worth_scope` and moves excluded assets/linked liabilities into `excluded_holdings` and `net_worth_adjustment_gain_loss`. A restricted holding without an FX rate is left out, said in the package note and in `/reports/data-quality`; it fails no report.
- `unrealized_fx_gain_loss` compares foreign-currency balances at report spot FX against historical base cost (excluding legacy `FX_REVALUATION` entries); `net_worth_adjustment_gain_loss` captures non-ledger portfolio/manual deltas explicitly.

### <a id="internal-transfer-net-worth-neutrality"></a>Internal-transfer net-worth neutrality

- Reports look for no transfers of their own. [`book`](../book/readme.md) decides from all rows which two are the two sides of one own transfer, and books them so that they touch neither income nor spending. Every report reads those entries.

### Report integrity across account and source lifecycles

- `1199` Processing has the nature `cash_in_transit`, so it reports as **Cash in transit**. The securities split of a brokerage account assigns rounding residuals deterministically.
- Archived accounts remain included for historical reporting dates; coverage checks (`GET /api/reports/coverage`) bound the default/All cockpit window at `opening_coverage_start` and expose `limiting_accounts` + `latest_statement_end`.
- Home surfaces `HomeActionBanner` (`needs_action` prioritized before unmatched queue).
