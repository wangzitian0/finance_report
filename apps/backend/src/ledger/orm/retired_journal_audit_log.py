"""Dormant Expand/Contract Step 1 tombstone for retired journal_audit_log (#3332)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Text, event
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import UUIDMixin


class _RetiredJournalAuditLog(Base, UUIDMixin):
    """Dormant schema tombstone for retired journal_audit_log (Expand/Contract Step 1)."""

    __tablename__ = "journal_audit_log"

    entry_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journal_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    old_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    new_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


def _reject_retired_write(_mapper: object, _connection: object, _target: object) -> None:
    raise RuntimeError("journal_audit_log is retired; writes are forbidden (Expand/Contract Step 1, #3332)")


event.listen(_RetiredJournalAuditLog, "before_insert", _reject_retired_write)
event.listen(_RetiredJournalAuditLog, "before_update", _reject_retired_write)
event.listen(_RetiredJournalAuditLog, "before_delete", _reject_retired_write)


__all__: list[str] = []
