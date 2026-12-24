# `counter` — a table with no code (middleware package)

> Package model: [`../meta/readme.md`](../meta/readme.md). Implementation: [`apps/backend/src/counter`](../../apps/backend/src/counter).

## State

`counter` was built to count named events per user. No router, report or job ever called it, and its code is
deleted. What remains is the ORM model of the table that migration
`apps/backend/migrations/versions/0048_counter_tally.py` created.

## Storage

`counter_tally(user_id, key, count)` has the composite primary key `(user_id, key)` and the index
`ix_counter_tally_key`. No code reads or writes it. The model stays registered because the schema contract
compares `Base.metadata` with the database. A later change can drop the table with a migration and remove
the package.

## Public interface

`__all__` of `src.counter` holds `register_orm` only.
