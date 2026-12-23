# Framework-Aware Personal Reporting SSOT

> **SSOT Key**: `framework_reporting` | Target-backward policy for `personal_us_gaap_like` and `personal_hkfrs_like` packages (not a statutory filing). **Explicitly out of scope for v1**: `CN/CAS framework output`, SEC/HKEX/XBRL filings.

## Direction Matrix

- **Source capture** (`Fact-forward`, /013): parsed statements/settlements.
- **Evidence control** (`Fact-forward`, /004): readiness & review blockers.
- **Canonical ledger** (`Fact-forward`, ): framework-neutral journal entries.
- **Portfolio subledger** (`Fact-forward`, ): holdings, lots, dividends, valuations.
- **Framework policy** (`Target-backward`, ): derives `required statements and schedules`, `report line mappings`, and `disclosure requirements and blocker conditions`.
- **Report assembly** (`Target-backward`, ): renders assembled `PersonalReportPackageDocument`.

## Read-Only Contract & Minimum V1 Policy Matrix

The policy layer (`apps/backend/src/reporting/extension/framework_policy.py`) is strictly `read-only` over `source records`, `journal entries`, `portfolio lots`, `market data`, and `report snapshots` (and `does not parse settlements`).

Covers across `recognition`, `measurement`, `classification`, `presentation`, and `disclosure`:
- `Cash and bank accounts`
- `Listed equities and ETFs`
- `Funds and money-market products`
- `Dividends and interest`
- `Brokerage fees`
- `FX`
- `RSU, ESOP, and options`
- `Property, mortgage, and private/manual assets`

## Nature Placement

`apps/backend/src/reporting/base/nature_policy.py` maps every (`AccountNature`, standard) pair to a balance-sheet line, an income-statement line (only where no transaction category decides it), a cash-flow activity and an is-cash flag. It also maps every manual valuation component type and holding asset type to a nature. Where the mapping gives an answer, it decides the line and the matrix above does not (#3508):

- **Balance sheet:** the confirmed nature of a ledger account decides its line. A manual valuation takes the nature of its component type (a property whose note carries `holding_intent: investment` is `investment_property`). The securities of a brokerage account are split by the asset type of each holding; the account totals are kept to the cent. A holding without an asset type keeps the securities line.
- **Income statement:** a nature with its own line (interest and dividends received, investment gain, FX gain and loss, interest expense, investment fee, withholding tax, investment loss) wins over the transaction category. Operating and unclassified accounts keep the category line.
- **Cash flow:** see the activity table in `readme.md`.
- **No nature:** the line stays where the policy matrix puts it, equity goes to `equity.owner_equity`, and readiness shows `account_nature_unclassified` where the missing nature changes where an amount lands (`readme.md`).

The standards differ in: the listed-securities line; investment property (HK-like has its own line, US-like shows manual private assets); interest and dividends received (US-like operating, HK-like investing); interest paid (US-like operating, HK-like financing). `FX_LOSS` shares the FX gain/loss line of the income section, so its amount is subtracted there.

The matrix above still fills the policy metadata of a frozen package (decisions, gaps and their evidence).

## AI Boundary, Readiness Blockers & L1 Registry

- AI suggestions enter trusted output only as structured fields (`source anchor`, `confidence tier`, `review state`, `policy field name`, `accepted value`); reporting `must never calculate trusted monetary totals from free-form AI text`.
- `Framework-aware report readiness must block trusted output` on `unsupported_framework`, `missing_framework_policy_result`, `unsupported_policy_domain`, `framework_policy_missing_dimensions`, `framework_ai_suggestion_unreviewed`, `missing_valuation_basis`, `stale_market_data` (> 90 days), `account_nature_unclassified`, or `position_asset_type_missing`.
- Central L1 registry (`common/reporting/readme.md`) maps L2 categories deterministically to statement lines (`GET /api/reports/package`).
