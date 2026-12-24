# `reporting` — financial report generation over the ledger (domain package)

> Conforming backend implementation: `apps/backend/src/reporting/`. FX lookup/conversion and manual valuation lines import `pricing` (`common/pricing/readme.md`). See also: `common/ledger/readme.md#decimal-rule`, `common/ledger/readme.md#entry-balance`, `common/reconciliation/readme.md#thresholds`.

## Why

Balance sheet, income statement, cash flow, and net worth read posted/reconciled ledger facts, `pricing` FX/valuations, and `portfolio` holdings through unified read-only views without mutating ledger state.

## Status

`status="active"`, `tier="CODE-ONLY"`. Core modules: `base/{types,l1_registry,report_package_contract,statement_articulation_verifier}.py` and `extension/{_core,balance_sheet,income_statement,cash_flow,net_worth,lineage,internal_transfer,framework_report,package_document,report_traceability,report_package,reporting_snapshot,reporting_calc}.py` (portfolio market valuation basis moved to `src.portfolio`; three-statement hard articulation verifier `verify_three_statement_articulation` lives in `base/statement_articulation_verifier.py`).

## SSOT: report calculation rules

### Report snapshot determinism

- `report_snapshots` persists frozen report payloads (`is_latest` unique per point-in-time or range key, `start_date <= as_of_date`).
- `PersonalReportPackageDocument` uses `report_type = package`, freezing period, framework, readiness, source-trust summary, traceability appendix, section payloads, and extraction's `StatementDispositionPolicySnapshot`.
- `POST /api/reports/package/snapshots` persists a snapshot (`trusted` only when readiness is `ready`/`generated`/`stale` with zero blockers; otherwise `draft`). `GET /api/reports/package/snapshots` and `GET /api/reports/package/snapshots/{snapshot_id}` reopen frozen payloads without recalculation.
- Exports (`GET /api/reports/exports` and `GET /api/reports/package/snapshots/{snapshot_id}/exports?format=json|csv`) declare headers through `ExportStreamEnvelope` (`apps/backend/src/schemas/streaming.py`).

### Report types

- **Balance Sheet** (`GET /api/reports/balance-sheet`): point-in-time equation `Total Assets = Total Liabilities + Total Equity + Net Income + Unrealized FX Gain/Loss + Net Worth Adjustment Gain/Loss`.
- **Opening balances**: `POST /api/accounts/opening-balances` creates one balanced posted entry in base currency against `3199 Opening Balance Equity`; all reports read it through the normal ledger query (`common/ledger/readme.md`).
- **Cash flow** (`GET /api/reports/cash-flow`, `GET /api/reports/cash-flow/line-events`): journal-entry event projection. Bridge invariant: `classified + unclassified_cash + fx + opening_stock_adjustment = ending_cash - beginning_cash`. Missing FX fails closed. The activity follows the reporting standard of the user.
- **Which accounts are cash** (cash flow, its drill-down and export, the package): one set serves the cash-flow statement and the balance-sheet cash check. It is the approved custody selection (`PackageCashInputs`, `resolve_cash_flow_custody_ids`; bank asset accounts with `code != "1300"` and brokerage asset accounts with cash balances or movements) **and** every asset account with a confirmed cash nature (`cash`, `cash_in_transit`), whether or not it has a statement. Any other confirmed nature adds nothing. An asset account **without** a nature is cash by the code and name rule (`looks_like_cash_account`) only where the caller has no custody set at all (`None`: the cash-flow statement of a user without any statement). An empty custody set (every package without a bound cash account, or statements that bind none) never takes an account for cash by its name. While it is open what an account holds, the statement lists it in `unconfirmed_cash_accounts` and stays `unproven` (`cash_identity_compatibility_fallback` without a custody set, `cash_identity_missing` with an empty one). `1199` Processing joins when any account is cash. With an empty custody set, no cash account and nothing to name, the statement is `proven` at `0.00` when no unbacked asset cash lines exist.
- **Cash-flow activity** is stated by each counterpart (non-cash) line, never guessed from names. A system event whose producer names it (`investment_buy`, `investment_sell`, and `debt_transfer_settlement` for the row of a card or a loan: Financing) keeps one activity for the whole entry. Otherwise the first rule that applies decides:

  | Counterpart line | Activity |
  |---|---|
  | Equity line that restates a balance: system-managed account (opening balance, unexplained gap), `opening_balance` lines, entries a system producer posted, the valuation reserve | Unclassified |
  | **Stated by a person** (entry typed or confirmed: `source_type` `manual` or `user_confirmed`) on an asset or liability line, anchored entry: a reviewed intent or the line's category, as in the two rows below | What it states, whatever the nature of the account |
  | Account with a confirmed nature | `NATURE_PLACEMENTS[(nature, standard)]` (`framework-reporting.md`); a nature without an activity is Unclassified |
  | Equity account a person holds, without a nature | Financing: owner capital is the only nature a person can give it |
  | Asset account without a nature, anchored entry | Investing for a reviewed intent `investment_purchase`/`investment_sale` or category `INVESTMENT_TRADE`; Operating for category `SETTLEMENT` |
  | Liability account without a nature, anchored entry | Financing for a reviewed intent `loan_principal`/`card_repayment` or category `LOAN_PRINCIPAL`/`CARD_REPAYMENT`; Operating for category `SETTLEMENT` |
  | Income or expense account without a nature, with a category | The activity of the nature that the category table gives the line's category (anchored entry) |
  | Income or expense account without a nature or a placing category, in an entry that sells an asset: cash comes in and an asset counterpart line is credited | The activity of the sold asset lines, Unclassified included (IAS 7.16: disposal proceeds are not operating). Unclassified when the sold assets have different activities |
  | Any other income or expense account without a nature | Operating |
  | Liability account against `transfer_in`/`transfer_out`/`transfer_settlement` cash | Financing |
  | `transfer_in_opening_balance` cash | None: it corrects the opening stock |
  | Anything else | Unclassified, and the report is `unproven` |

  The reviewed intent is read from the decision that authorized the posting (`reviewed_intents_by_anchor`). An entry whose lines state different activities is split across them only when all its lines are in one currency and add up to the cash that moved; otherwise all of its cash stays unclassified. A typed entry states its category in the line tag `economic_category`, which the journal form offers on asset and liability lines; it wins over the nature of the account. `event_lineage` holds one record per activity of an entry.
- **Reporting standard:** one user setting, `personal_us_gaap_like` (default) or `personal_hkfrs_like`, stored in `users.reporting_standard` and served by `GET`/`PUT /api/users/me/settings/reporting-standard`. The package (preview, snapshot, readiness), the cash-flow statement, its drill-down and export read it through `get_effective_reporting_standard`. An explicit `framework_id` of the package or export API wins, and a frozen snapshot records the standard it used.
- **Net worth time-series** (`GET /api/reports/net-worth/timeseries`): capped at 366 daily/monthly points computed from pre-period balances + daily movements + spot FX (`get_exchange_rate_series`) + manual/portfolio valuations, matching `generate_balance_sheet` on each point date. Points with omitted non-zero foreign-currency balances mark `incomplete=True` and `missing_fx_currencies`, and `fx_warnings` lists `missing_fx_rate_partial_skip` entries for returned points.
- **Net worth allocation** (`GET /api/reports/net-worth/allocation`): signed base-currency breakdown by `asset_class x liquidity_class x source_currency`, reconciling to `net_worth` with drill-through `source_lines`.
- **Investment performance schedule** (`GET /api/portfolio/performance/report-schedule`): query params `period_start`, `period_end`, `as_of_date`, `currency`. Returns Decimal-safe schedule fields: `period_start`, `period_end`, `as_of_date`, `currency`, `xirr`, `time_weighted_return`, `money_weighted_return`, `realized_pnl`, `unrealized_pnl`, `dividend_income`, `dividend_yield`, `holdings`, `allocation`, `data_freshness`, `stale_holdings`, `source_links`, `notes`.
- **Annualized income**: included inside `PersonalReportPackageDocument` over trailing 365 days using trailing average FX rates (`standalone /api/income/annualized` removed in `#3010`).
- **Account lineage** (`GET /api/reports/account-lineage`): tenant-scoped contributing posted/reconciled journal lines for `account_id`.
- **Report line provenance**: `imported | manual | derived | null` plus `allocation_source_type`.

### Personal financial-report package contract

- `GET /api/reports/package` returns bounded `PersonalReportPackagePreview` (keeping every section plus paginated details via `GET /api/reports/cash-flow/line-events`, `GET /api/reports/package/line-details`, and `GET /api/reports/package/manifest-entries`).
- The assembler writes document `schema_version` `3`; a frozen version `2` snapshot stays readable and exportable (`framework-reporting.md`).
- Required sections: `balance_sheet`, `income_statement`, `cash_flow`, `investment_performance`, `annualized_income_long_term`, `notes`, `traceability_appendix`.
- Required notes: `basis-of-preparation`, `reporting-period-and-currency`, `valuation-basis`, `investment-market-data`, `source-confidence-review`, `restricted-asset-treatment`, plus explicit non-compliance disclosure.
- Classification blockers never fail a report. `account_nature_unclassified` names only the accounts whose missing nature changes where an amount lands: asset and liability accounts with posted lines on or before the as-of date, and income or expense accounts with a line in the period that has no category of the category table (`reconciliation`). Equity accounts are never named, because owner capital is the only nature a person can give them. Until a nature is confirmed, amounts stay on the line that the account type or the category gives (equity: `equity.owner_equity`). `position_asset_type_missing` names every position whose newest statement snapshot states no asset type. A later statement that states the type clears it. A holding that only a trade records never blocks, because nothing in the app can state its type. An untyped holding on the sheet stays on the securities line of the standard, and the package note `holding-asset-type-unknown` names it.
- Package readiness is produced solely by `PackageAssembler` (`assemble` and `evaluate_readiness` share `shared_current_authority` from `#2602`). Workflow and advisor consume `current_package_readiness`; no secondary readiness derivation is allowed.
- Data quality (`GET /api/reports/data-quality`) grades adjacent statement gaps: zero-change (`|delta| <= 0.10`), tiny (`< 0.1%`, absorbed in `3198`), or material (`>= 0.1%`, `UPLOAD_STATEMENT` action items) plus trailing staleness prompts. An empty ledger (`0` statements, `0` entries, `0` transactions) returns `C_ATTENTION_NEEDED` with an `upload_first_statement` (`UPLOAD_STATEMENT`) action item instead of `A_AUDIT_READY`.
- Cash flow (`CashFlowAndPackagePanels`) displays an amber `"⚠ Opening gap adjustment (3198)"`, lists `cash_bridge.opening_gap_months` when intermediate months are missing, and shows an `/upload` prompt instead of `"✓ Reconciles"` whenever a non-zero `opening_stock_adjustment` plug is present.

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
- **Net worth scope (`include_restricted`)**: defaults to `DEFAULT_INCLUDE_RESTRICTED = True` (`DEFAULT_INCLUDE_RESTRICTED = true` in `hooks/useReportFilters.ts`); `PACKAGE_INCLUDE_RESTRICTED = False` in the package view. `include_restricted=false` delegates to `pricing.split_net_worth_scope` and moves excluded assets/linked liabilities into `excluded_holdings` and `net_worth_adjustment_gain_loss`. Restricted-holding FX gaps degrade to warnings on `/reports/data-quality` and package blockers without failing the balance sheet.
- `unrealized_fx_gain_loss` compares foreign-currency balances at report spot FX against historical base cost (excluding legacy `FX_REVALUATION` entries); `net_worth_adjustment_gain_loss` captures non-ledger portfolio/manual deltas explicitly.

### <a id="internal-transfer-net-worth-neutrality"></a>Internal-transfer net-worth neutrality

- Internal own-account transfers cancel to `-fee` (`classify_internal_transfer`). Reporting loads anchored `fx_conversions` rows plus conservative raw-ledger matches (`discover_fx_conversions`), deduplicates unordered entry pairs, and excludes matched legs from income/expense aggregation while attributing holding-period FX moves to unrealized revaluation.

### Report integrity across account and source lifecycles

- `1199` Processing has the nature `cash_in_transit`, so it reports as **Cash in transit**. The securities split of a brokerage account assigns rounding residuals deterministically.
- Archived accounts remain included for historical reporting dates; coverage checks (`GET /api/reports/coverage`) bound the default/All cockpit window at `opening_coverage_start` and expose `limiting_accounts` + `latest_statement_end`.
- Home surfaces `HomeActionBanner` (`needs_action` prioritized before unmatched queue; unapproved Stage-1 transactions excluded from Stage-2 purity blockers).
