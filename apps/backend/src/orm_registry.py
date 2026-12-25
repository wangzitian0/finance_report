"""Eager model discovery — import every model module for its registration side effect.

Importing a model module runs its class definitions, which register the mapped
classes on ``src.database.Base.metadata``. SQLAlchemy needs *all* models loaded
before ``Base.metadata.create_all`` (test schema build) or Alembic autogenerate
can see the full schema, and before cross-module string relationships can be
configured.

This module replaces the former ``src.models._registry`` (issue #1461,
*, dissolved #1675 D6 — the final models-decentralization
slice). Discovery sites import this module explicitly:

* ``migrations/env.py``      — Alembic autogenerate target metadata
* ``tests/conftest.py``      — per-worker ``create_all`` schema build
* ``src/main.py``            — eager mapper registration at app startup
* ``common/meta/extension/generate_db_schema_reference.py`` — schema reference generation

This is NOT a re-export facade: it publishes no symbols (``__all__`` is empty).
Other code must import each model from its owning package's published root
(``from src.extraction import AtomicTransaction``), never from here.
"""

from __future__ import annotations

# Every package that owns ORM entities registers its mappers on
# Base.metadata via its published root import; importing each root is the
# whole side effect (#1675 — the fact family, statement envelope, and every
# other domain's ORM all moved out of the former src/models/).
import src.advisor
import src.audit
import src.book
import src.counter
import src.extraction
import src.identity
import src.ledger
import src.platform
import src.portfolio
import src.pricing
import src.reconciliation
import src.reporting
import src.workflow

for _pkg in (
    src.platform,
    src.audit,
    src.identity,
    src.counter,
    src.ledger,
    src.pricing,
    src.extraction,
    src.reconciliation,
    src.book,
    src.portfolio,
    src.reporting,
    src.advisor,
    src.workflow,
):
    _pkg.register_orm()

__all__: list[str] = []
