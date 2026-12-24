"""``counter`` — storage only: the ``counter_tally`` table that a migration created.

No code reads or writes the table. The model stays registered so that the schema
in ``Base.metadata`` matches the database. See ``common/counter/readme.md``.
"""

from __future__ import annotations

__all__ = ["register_orm"]


def register_orm() -> None:
    """Register counter ORM mappers on Base.metadata."""
    from src.counter.extension import sql as _sql  # noqa: F401
