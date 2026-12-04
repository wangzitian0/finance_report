# `platform` — Foundation Infra & Transactional Outbox (`infra`, L1)

> Package model: [`../meta/readme.md`](../meta/readme.md).
>
> This `common/platform/` directory is the **spec + review surface**; the
> conforming implementation lives at [`apps/backend/src/platform`](../../apps/backend/src/platform).

## Why

This `infra` (L1) foundation package provides shared application primitives (`AppConfig`, `BaseAppException` hierarchy, `TimestampMixin`/`UserOwnedMixin`/`UUIDMixin`, `BASE_CURRENCY_KEY`, `RateLimiter`, pagination helpers) alongside a single transactional **Outbox EventBus** so any bounded context can *publish a domain event as a fact* and react post-commit without new infrastructure (one PostgreSQL table, no broker or `LISTEN/NOTIFY`).

## The transactional outbox in one paragraph

A producer `publish`es a **DomainEvent** through an **OutboxEventBus** built from the *same* `AsyncSession` making the domain state change. The bus INSERTs the event into the shared **outbox** table **in that transaction**, so the event and state change **commit together or roll back together** — atomic by construction. A separate **OutboxRelay** later reads committed `pending` rows in id order, dispatches each to subscribed handlers, and marks them `published`. Because the relay only reads committed rows, **dispatch is inherently post-commit**.

```text
producer ──publish(event)──▶ OutboxEventBus ──INSERT──▶ outbox(status=pending)
                                                            │
  (same txn as domain write) ──caller commit()──────────────┘
                                                            ▼
                            OutboxRelay.run_once() ──read pending──▶ handler(event) ──▶ published
```

## Ubiquitous language

- **DomainEvent** (`base/event.py`) — an immutable fact carrying `event_type` (`"<pkg>.<Name>"`) and `occurred_at` (UTC); subclasses override `payload()`.
- **outbox** — shared table owned by `platform`; rows start `pending` and move to `published` or `failed`.
- **relay** — post-commit dispatcher reading committed `pending` rows in order and invoking subscribed handlers.
- **at-least-once + idempotent** — crash recovery can redeliver a row; handlers MUST be idempotent.

## Usage

```python
from src.platform import OutboxEventBus, OutboxRelay, SubscriberRegistry

# Write side — atomic with domain change (same session, one commit)
bus = OutboxEventBus(db, source_pkg="counter")
bus.publish(event)
await db.commit()

# Read side — post-commit dispatch
registry = SubscriberRegistry()
registry.subscribe("counter.Incremented", my_idempotent_handler)
relay = OutboxRelay(registry)
await relay.run_once(relay_session)
```

`RecordingEventBus` is an in-memory fake for unit tests that assert *what was published* without a database.

## Running the relay (wired at the app composition root, #1642)

`run_once(session)` drains one batch. Durable subscription wiring lives in `apps/backend/src/main.py`:

1. The composition root builds one shared `SubscriberRegistry`.
2. Consumer packages publish wiring helpers (`subscribe_price_ingest`, etc.) invoked at the composition root because `platform` (L1 `infra`) never imports `domain` (L3) packages.
3. A startup background task drains the outbox each poll interval via `run_once` on a fresh session. Handlers may be sync or coroutine functions.

## Outbox Concurrency and Dead-Letter Isolation

`SqlOutboxRepository.fetch_pending` claims pending rows with `FOR UPDATE SKIP LOCKED` across concurrent relay loops. `OutboxRelay.run_once` runs each row inside a savepoint. On handler failure, `record_failure` increments `attempt_count` and stores `last_error`. Rows that reach `max_attempts` move to `STATUS_FAILED` (`"failed"`) and emit `finance.outbox.dead_letter` (`0078_outbox_dead_letter.py`).

## Rate Limiting (`RateLimiter`)

`RateLimiter` provides `is_allowed_async` and `reset_async` for auth routes and global API middleware, using an atomic Redis Lua sliding window when `REDIS_URL` is set and a bounded in-memory sliding window (`max_keys = 10_000`) otherwise.

## Layers (`base` / `extension`)

The package follows strict leaf layering ([`../meta/base/layering.py`](../meta/base/layering.py)):

| layer | what lives here |
|---|---|
| `base/` | Pure domain-neutral primitives: `AppConfig`/`get_config` (`config.py`), `require_base_currency`/`BASE_CURRENCY_KEY` (`currency.py`), `DomainError` & HTTP error hierarchy (`errors.py`), `validate_internal_action_href` (`href.py`), `DomainEvent` (`event.py`), `EventBus`/`SubscriberRegistry` (`bus.py`), and `OutboxRepository` port (`outbox.py`). |
| `extension/` | Imperative & SQLAlchemy adapters: mixins/pagination/tenancy helpers, `OutboxEventBus`/`RecordingEventBus` (`bus.py`), `OutboxRelay` (`relay.py`), `OutboxRecord` + `SqlOutboxRepository` (`sql.py`), and `RateLimiter` (`rate_limit.py`). |

## Public interface (`__all__` in `apps/backend/src/platform/__init__.py`)

Exports `AppConfig`, `BASE_CURRENCY_KEY`, `DomainEvent`, `EventBus`, `OutboxEventBus`, `RecordingEventBus`, `SubscriberRegistry`, `OutboxRelay`, `STATUS_FAILED`, `OutboxRepository`, `Outbox`, `RateLimitConfig`, `RateLimitState`, `RateLimiter`, `TimestampMixin`, `UserOwnedMixin`, `UUIDMixin`, `DomainError`, `BaseAppException`, HTTP error subclasses, `require_base_currency`, `validate_internal_action_href`, `get_client_ip`, `get_owned_or_raise`, and `paginate`.

## Storage & Governance

`outbox` table (`0049_add_outbox.py`, `0078_outbox_dead_letter.py`) uses plain text `status` with index `(status, id)`. Atomicity and post-commit dispatch are proven by DB-backed platform tests; `common.meta.extension.app_boundary` and `common.meta.extension.base_purity` enforce L1 layering and purity boundaries.
