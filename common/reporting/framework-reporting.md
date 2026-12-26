# Framework-Aware Personal Reporting SSOT

> **SSOT Key**: `framework_reporting` | Target-backward policy for `personal_us_gaap_like` and `personal_hkfrs_like` packages (not a statutory filing). **Explicitly out of scope for v1**: `CN/CAS framework output`, SEC/HKEX/XBRL filings.

## Direction Matrix

- **Source capture** (`Fact-forward`, /013): parsed statements/settlements.
- **Evidence control** (`Fact-forward`, /004): readiness and the open points of the book.
- **Canonical ledger** (`Fact-forward`, ): framework-neutral journal entries.
- **Portfolio subledger** (`Fact-forward`, ): holdings, lots, dividends, valuations.
- **Nature placement** (`Target-backward`, ): derives `report line mappings` and cash-flow activity from the nature of each account and the selected standard.
- **Report assembly** (`Target-backward`, ): renders assembled `PersonalReportPackageDocument`.

## Read-Only Contract

Report assembly is strictly `read-only` over `source records`, `journal entries`, `portfolio lots`, `market data`, and `report snapshots` (and `does not parse settlements`).

## Nature Placement

`apps/backend/src/reporting/base/nature_policy.py` maps every (`AccountNature`, standard) pair to a balance-sheet line, an income-statement line (only where no transaction category decides it), a cash-flow activity and an is-cash flag. It also maps every manual valuation component type and holding asset type to a nature. It is the only source of report lines for accounts, holdings and manual valuations (#3508):

- **Balance sheet:** the nature of a ledger account (confirmed, else suggested) decides its line. A manual valuation takes the nature of its component type (a property whose note carries `holding_intent: investment` is `investment_property`). The securities of a brokerage account are split by the asset type of each holding; the account totals are kept to the cent. A holding without an asset type keeps the securities line.
- **Income statement:** a nature with its own line (interest and dividends received, investment gain, FX gain and loss, interest expense, investment fee, withholding tax, investment loss) wins over the transaction category. Operating and unclassified accounts keep the category line.
- **Cash flow:** see the activity table in `readme.md`.
- **No nature:** the balance-sheet line follows the account type. An asset is cash and cash equivalents, or the securities line when its account code marks it as holding securities; a liability is financial liabilities; equity is `equity.owner_equity`. The report never fails for it, and the list of open points names the account where the missing nature changes where an amount lands (`common/book/readme.md`).

The standards differ in: the listed-securities line; investment property (HK-like has its own line, US-like shows manual private assets); interest and dividends received (US-like operating, HK-like investing); interest paid (US-like operating, HK-like financing). `FX_LOSS` shares the FX gain/loss line of the income section, so its amount is subtracted there.

## Frozen Package Versions

The assembler writes `PersonalReportPackageDocument` with `schema_version` `3`. A snapshot with `schema_version` `2` also stores `framework_policy`, the decisions of the policy matrix that #3508 removed. It is read-only (`base/frozen_policy_types.py`): it opens and exports as it was frozen, with the CSV columns that its own contract names. A version `3` CSV names the evidence of each row in `evidence_bundle_references`.

## AI Boundary, Readiness & L1 Registry

- AI suggestions enter trusted output only as structured fields (`source anchor`, `confidence tier`, `review state`, `policy field name`, `accepted value`); reporting `must never calculate trusted monetary totals from free-form AI text`.
- A package is `blocked` only while its figures contradict each other (the checks of `verify_three_statement_articulation`) or a section is for another period or currency (`extension/package_document.py`). Open points never block it: the package is `ready` and lists them.
- Central L1 registry (`common/reporting/readme.md`) maps L2 categories deterministically to statement lines (`GET /api/reports/package`).
