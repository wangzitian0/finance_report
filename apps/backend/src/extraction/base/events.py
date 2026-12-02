"""``StatementApproved`` — domain event emitted when a statement passes Stage 1 approval."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from src.platform.base import DomainEvent

EVENT_TYPE = "extraction.StatementApproved"


@dataclass(frozen=True)
class StatementApproved(DomainEvent):
    """Domain event announcing a Stage-1-approved statement ready for downstream disposition."""

    statement_id: UUID
    user_id: UUID
    account_id: UUID | None
    currency: str | None
    period_start: date | None
    period_end: date | None
    transaction_ids: tuple[UUID, ...]

    @classmethod
    def create(
        cls,
        *,
        statement_id: UUID,
        user_id: UUID,
        account_id: UUID | None,
        currency: str | None,
        period_start: date | None,
        period_end: date | None,
        transaction_ids: tuple[UUID, ...] = (),
        occurred_at: datetime | None = None,
    ) -> StatementApproved:
        resolved_occurred_at = occurred_at if occurred_at is not None else datetime.now(UTC)
        return cls(
            event_type=EVENT_TYPE,
            occurred_at=resolved_occurred_at,
            statement_id=statement_id,
            user_id=user_id,
            account_id=account_id,
            currency=currency,
            period_start=period_start,
            period_end=period_end,
            transaction_ids=tuple(transaction_ids),
        )

    def payload(self) -> dict[str, object]:
        return {
            "aggregate_id": str(self.statement_id),
            "statement_id": str(self.statement_id),
            "user_id": str(self.user_id),
            "account_id": str(self.account_id) if self.account_id is not None else None,
            "currency": self.currency,
            "period_start": self.period_start.isoformat() if self.period_start is not None else None,
            "period_end": self.period_end.isoformat() if self.period_end is not None else None,
            "transaction_ids": [str(tid) for tid in self.transaction_ids],
            "occurred_at": self.occurred_at.isoformat(),
        }
