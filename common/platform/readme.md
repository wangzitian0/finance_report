# `platform` — Foundation Infra (`infra`, L1)

> Package model: [`../meta/readme.md`](../meta/readme.md).
>
> This `common/platform/` directory is the **spec + review surface**; the
> conforming implementation lives at [`apps/backend/src/platform`](../../apps/backend/src/platform).

## Why

This `infra` (L1) foundation package provides shared application primitives (`AppConfig`, `BaseAppException` hierarchy, `TimestampMixin`/`UserOwnedMixin`/`UUIDMixin`, `BASE_CURRENCY_KEY`, `RateLimiter`, pagination helpers).

## The unused `outbox` table

The package also defines the model of the `outbox` table (`extension/sql.py`). No code reads or writes it: the event bus that filled it is deleted, because none of its events had a subscriber that acted on them. A later change can drop the table with a migration.

## Rate Limiting (`RateLimiter`)

`RateLimiter` provides `is_allowed_async` and `reset_async` for auth routes and global API middleware, using an atomic Redis Lua sliding window when `REDIS_URL` is set and a bounded in-memory sliding window (`max_keys = 10_000`) otherwise.

## Layers (`base` / `extension`)

The package follows strict leaf layering ([`../meta/base/layering.py`](../meta/base/layering.py)):

| layer | what lives here |
|---|---|
| `base/` | Pure domain-neutral primitives: `require_base_currency` (`currency.py`), `DomainError` & HTTP error hierarchy (`errors.py`), `validate_internal_action_href` (`href.py`) and response schemas (`schemas.py`). |
| `orm/` | `AppConfig`/`BASE_CURRENCY_KEY` (`app_config.py`) and the model mixins (`base.py`). |
| `extension/` | Imperative & SQLAlchemy adapters: pagination/tenancy helpers (`queries.py`), `OutboxRecord` table model (`sql.py`), and `RateLimiter` (`rate_limit.py`). |

## Public interface (`__all__` in `apps/backend/src/platform/__init__.py`)

Exports `AppConfig`, `BASE_CURRENCY_KEY`, `RateLimitConfig`, `RateLimitState`, `RateLimiter`, `TimestampMixin`, `UserOwnedMixin`, `UUIDMixin`, `DomainError`, `BaseAppException`, HTTP error subclasses, `require_base_currency`, `validate_internal_action_href`, `get_client_ip`, `get_owned_or_raise`, and `paginate`.

## Storage & Governance

The `outbox` table comes from `0049_add_outbox.py` and `0078_outbox_dead_letter.py`. `common.meta.extension.app_boundary` and `common.meta.extension.base_purity` enforce L1 layering and purity boundaries.
