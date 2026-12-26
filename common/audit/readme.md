# `audit` — the number governor

Peer to [`meta`](../meta/readme.md): `audit.base` defines the Shared-Kernel value types (`Money`, `Currency`, `ExchangeRate`, `CurrencyBalances`, `Ratio`, `Quantity`, `Unit`, `UnitPrice`). One physical Python kernel lives in `apps/backend/src/audit/`, bridged by `common/audit/__init__.py` and mirrored to `apps/frontend/src/lib/audit/` via `conformance/vectors.json`. Digests (`canonical_json_digest`, `text_digest`) are single-owned in `apps/backend/src/audit/digest.py`. See: common/ledger/readme.md#decimal-rule.

## Balance-chain tolerance

`STATEMENT_BALANCE_TOLERANCE` (`0.001`) in `audit.base` is the single tolerance of the balance chain.

## Source-type trust hierarchy (provenance)

`JournalEntrySourceType` ranks user provenance `manual > user_confirmed > auto_matched > auto_parsed`. Conflicting facts never downgrade higher-trust provenance or overwrite `manual` entries automatically.

<a id="base-packages"></a>
## Base packages (value-type narrow waists)

Shared-Kernel value types prevent raw `float` or unit mixing (`Money`/`ExchangeRate`: 2 dp `ROUND_HALF_EVEN`; `Ratio`: percent 2 dp `ROUND_HALF_UP`; `Quantity`: 6 dp `ROUND_HALF_UP`; `UnitPrice`: 6 dp `ROUND_HALF_UP`).

### Raw Decimal boundary policy

`Decimal` is the storage/interchange substrate, not a business type inside service/domain calculations.

#### Allowed raw Decimal boundaries

1. **Base packages** (`common/audit/*` and mirrors).
2. **DB models and migrations** (`Numeric` columns -> wrap into `Money`/`Ratio`/`Quantity` on entry).
3. **Schemas and API contracts** (string-backed decimal fields).
4. **Parser and provider adapters** (external parse before domain handoff).
5. **Tests, fixtures, and generated code**.

#### No Python boundary codec

The Python kernel keeps no wire codec (`wire.py` and `Invalid*PayloadError` removed); coercion lives in `decimal_scalar.py`.

#### Forbidden raw Decimal zones

Raw `Decimal` business math is forbidden in migrated `service/domain calculations` and frontend components (use `Money` + `ExchangeRate`, `Ratio`, `Quantity`, `UnitPrice`, and `lib/audit/*`).

Related: [common/audit/money/readme.md#money-type](money/readme.md#money-type) · [`../meta/readme.md`](../meta/readme.md)
