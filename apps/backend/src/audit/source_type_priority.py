"""The provenance vocabulary of a journal entry: ``source_type``.

:class:`JournalEntrySourceType` moved here from ``src/models/journal.py`` in #1675 D5. ``audit`` (L1 infra) can never
import upward into ``ledger`` (L3 domain), so the vocabulary lives here and the ledger ORM imports it downward
(``from src.audit import JournalEntrySourceType``).
"""

from __future__ import annotations

import enum
from typing import Literal

DataProvenance = Literal["imported", "manual", "derived"]


class JournalEntrySourceType(str, enum.Enum):
    """Source type of a journal entry."""

    MANUAL = "manual"
    USER_CONFIRMED = "user_confirmed"
    AUTO_MATCHED = "auto_matched"
    AUTO_PARSED = "auto_parsed"
    # NOTE: the legacy ``bank_statement`` value was retired in migration 0040
    # (#896). Data was migrated to ``auto_parsed`` in 0018 and no write path
    # emits it. ``normalize_source_type`` rejects it with ValueError.
    SYSTEM = "system"
    FX_REVALUATION = "fx_revaluation"
    # Worked out from the rows of the statements. Replaced as a whole, so never edited or voided.
    BOOK = "book"


STATEMENT_SOURCE_TYPES: tuple[JournalEntrySourceType, ...] = (
    JournalEntrySourceType.AUTO_PARSED,
    JournalEntrySourceType.AUTO_MATCHED,
    JournalEntrySourceType.USER_CONFIRMED,
)


def normalize_source_type(source_type: JournalEntrySourceType | str | None) -> JournalEntrySourceType:
    """Normalize a source type to the current values."""
    if source_type is None:
        return JournalEntrySourceType.MANUAL
    value = source_type.value if isinstance(source_type, JournalEntrySourceType) else str(source_type)
    return JournalEntrySourceType(value)
