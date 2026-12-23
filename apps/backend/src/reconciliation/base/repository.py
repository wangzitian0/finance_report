"""Reconciliation repository port (base layer)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any, Protocol
from uuid import UUID


# ``score_breakdown`` key of a row that a person's void released: the matching run never posts such a row.
RELEASED_BY_VOID = "released_by_void"


class ReconciliationRepository(Protocol):
    """Port for reconciliation matching reads/writes."""

    async def list_pending_transactions(self, user_id: UUID, limit: int | None = None) -> list[Any]: ...

    async def list_journal_candidates(
        self,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        source_types: Sequence[Any] | None = None,
    ) -> list[Any]: ...

    async def transactions_with_a_match(self, txn_ids: Sequence[UUID]) -> set[UUID]:
        """Return the rows that already have a current match, a rejected one included."""
        ...

    async def get_active_match(self, txn_id: UUID) -> Any | None: ...

    async def claim_transaction(self, txn_id: UUID) -> Any | None:
        """Serialize disposition selection and return an existing active winner."""
        ...

    async def claim_transaction_for_decision(self, txn_id: UUID) -> Any | None:
        """Serialize disposition selection and return the match that owns the row for a person's decision.

        A rejected suggestion is history and does not own the row.
        """
        ...

    async def was_released_by_void(self, txn_id: UUID) -> bool:
        """Say whether a person's void released this row, now or in the past."""
        ...

    async def add_match(self, match: Any) -> None: ...
